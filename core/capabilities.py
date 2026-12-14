# -*- coding: utf-8 -*-
"""能力宿主：程序里不写任何具体能力，能装什么全看商店清单。

分层只有两条：

    extras/<id>/            装好的能力（manifest.json + skill/ + scripts/）
    capabilities/state.json 装了什么、每只 Bot 用不用、参数与产物目录、商店源

能力的自我描述全部写在它自己的 ``manifest.json`` 里，宿主只认字段、不认名字：

    {
      "id": "live-clip", "name": "直播切片", "version": "1.0.0",
      "summary": "一句话", "apiVersion": 1, "minHost": "0.6.0",
      "skill": "skill",
      "run": {"cmd": ["{python}", "scripts/run.py", "--input", "{input}", "--out", "{out}"],
              "timeoutSec": 3600},
      "inputs":  [{"key": "input", "label": "视频文件", "type": "file", "accept": ".mp4"}],
      "params":  [{"key": "max_clips", "label": "条数上限", "type": "number", "default": 8}],
      "output":  {"defaultSubdir": "output"},
      "deps":    [{"id": "ffmpeg", "label": "ffmpeg", "check": ["ffmpeg", "-version"]}]
    }

商店清单（catalog）同样只是数据，指向能力包的 zip：

    {"apiVersion": 1, "capabilities": [
      {"id": "live-clip", "version": "1.0.0", "url": "https://…/live-clip-1.0.0.zip",
       "sha256": "…", "size": 12345, "minHost": "0.6.0"}]}

``url`` 也可以是本地路径（开发时把 zip 放本地就能装），相对路径按清单所在目录解析。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

CAPABILITY_API = 1

# 官方商店源：用户什么都不用填，打开商店就该看到列表。
DEFAULT_CATALOG = "https://raw.githubusercontent.com/space2009/multibot/main/capabilities/catalog.json"

# 各家 CLI 认的 skill 目录（相对 Bot 家目录），与 bot_home.SKILL_TARGET_DIRS 一致。
SKILL_TARGET_DIRS = (".claude/skills", ".agents/skills")


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _host_version() -> str:
    """宿主版本只用来对比 minHost，取 package.json；读不到就当未知。"""
    for base in (Path(getattr(sys, "_MEIPASS", ".")), Path(__file__).resolve().parent.parent):
        pkg = base / "package.json"
        if pkg.is_file():
            try:
                return str(json.loads(pkg.read_text(encoding="utf-8")).get("version") or "0.0.0")
            except (json.JSONDecodeError, OSError):
                continue
    return "0.0.0"


def _ver_tuple(text: str) -> tuple[int, ...]:
    parts: list[int] = []
    for piece in str(text or "").replace("-", ".").split("."):
        digits = "".join(ch for ch in piece if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts or [0])


def _newer(a: str, b: str) -> bool:
    """a 比 b 新。"""
    return _ver_tuple(a) > _ver_tuple(b)


_PYTHON_CACHE: dict[str, str] = {}


def _is_python_exe(path: str) -> bool:
    name = Path(path).name.lower()
    return name.startswith(("python", "pypy")) and name.endswith(".exe") or name in ("python", "python3")


def _resolve_python() -> str:
    """能力脚本用哪个 Python。

    打包后 sys.executable 是 multibot-backend.exe，拿它当解释器只会再拉起一个后端，
    所以这里必须找一个真的 python：先看环境变量指认的，再问 py 启动器，最后找 PATH。
    """
    if _PYTHON_CACHE.get("path"):
        return _PYTHON_CACHE["path"]

    picked = ""
    forced = str(os.environ.get("MULTIBOT_PYTHON") or "").strip()
    if forced and Path(forced).is_file():
        picked = forced
    if not picked and _is_python_exe(sys.executable or ""):
        picked = sys.executable
    if not picked:
        probe = [["py", "-3.12", "-c"], ["py", "-3", "-c"], ["python", "-c"], ["python3", "-c"]]
        for head in probe:
            cmd = head + ["import sys;print(sys.executable or '')"]
            try:
                proc = subprocess.run(
                    cmd, capture_output=True, text=True, timeout=30,
                    encoding="utf-8", errors="replace",
                )
            except (OSError, subprocess.SubprocessError):
                continue
            found = (proc.stdout or "").strip().splitlines()
            if proc.returncode == 0 and found and Path(found[-1]).is_file():
                picked = found[-1]
                break
    _PYTHON_CACHE["path"] = picked
    return picked


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _link_dir(link: Path, target: Path) -> bool:
    """把能力 skill 接进 Bot 家目录；符号链接不行就退回 junction。"""
    try:
        if link.is_symlink() or link.exists():
            return True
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
    if not (link.is_symlink() or link.exists()):
        return
    try:
        if link.is_symlink():
            link.unlink()
        elif link.is_dir():
            # junction 只能整目录删（内部是指针，不会删到源文件）
            os.rmdir(link)
        else:
            link.unlink()
    except OSError:
        shutil.rmtree(link, ignore_errors=True)


class CapabilityStore:
    """能力的安装、启用、配置与运行。宿主不关心能力具体干什么。"""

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
        self.runs_dir = base / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.tmp_dir = base / "tmp"
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        self.home_of = home_of
        self.bot_of = bot_of
        self.host_version = _host_version()
        self._active: dict[str, subprocess.Popen[Any]] = {}
        self._lock = threading.Lock()

    # ---------------------------------------------------------------- 状态

    def _state(self) -> dict[str, Any]:
        if not self.state_path.is_file():
            return {"catalogUrl": "", "installed": {}, "bots": {}}
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {"catalogUrl": "", "installed": {}, "bots": {}}
        if not isinstance(data, dict):
            return {"catalogUrl": "", "installed": {}, "bots": {}}
        data.setdefault("catalogUrl", "")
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

    def installed(self) -> list[dict[str, Any]]:
        """已装能力：目录在、manifest 读得出来才算。"""
        rows: list[dict[str, Any]] = []
        for item in sorted(p for p in self.root.iterdir() if p.is_dir()):
            manifest = self.manifest(item.name)
            if manifest is None:
                continue
            rows.append(self._wire(manifest, item))
        return rows

    def _wire(self, manifest: Mapping[str, Any], path: Path) -> dict[str, Any]:
        skill = str(manifest.get("skill") or "skill")
        skill_dir = path / skill
        host_ok = not manifest.get("minHost") or not _newer(str(manifest["minHost"]), self.host_version)
        return {
            "id": str(manifest.get("id")),
            "name": str(manifest.get("name") or manifest.get("id")),
            "version": str(manifest.get("version") or "0.0.0"),
            "summary": str(manifest.get("summary") or ""),
            "apiVersion": int(manifest.get("apiVersion") or 1),
            "minHost": str(manifest.get("minHost") or ""),
            "hostOk": host_ok,
            "path": str(path),
            "skillDir": str(skill_dir) if skill_dir.is_dir() else "",
            "inputs": _list_of(manifest.get("inputs")),
            "params": _list_of(manifest.get("params")),
            "deps": _list_of(manifest.get("deps")),
            "output": manifest.get("output") or {},
            "icon": str(manifest.get("icon") or ""),
        }

    # ---------------------------------------------------------------- 商店

    def set_catalog(self, source: str) -> str:
        data = self._state()
        data["catalogUrl"] = str(source or "").strip()
        self._save(data)
        return data["catalogUrl"]

    def _read_catalog(self, source: str) -> tuple[list[dict[str, Any]], str]:
        """清单可以是 http(s) 地址，也可以是本地文件/目录。"""
        if not source:
            return [], "未配置商店源"
        try:
            if source.startswith(("http://", "https://")):
                with urllib.request.urlopen(source, timeout=20) as resp:  # noqa: S310 - 用户自己填的源
                    raw = resp.read().decode("utf-8")
                origin = source.rsplit("/", 1)[0] if "/" in source else ""
            else:
                path = Path(source)
                if path.is_dir():
                    path = path / "catalog.json"
                if not path.is_file():
                    return [], f"找不到清单：{path}"
                raw = path.read_text(encoding="utf-8")
                origin = str(path.parent)
        except (OSError, ValueError) as exc:
            return [], f"清单读取失败：{exc}"
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            return [], f"清单不是合法 JSON：{exc}"
        items = data.get("capabilities") if isinstance(data, dict) else None
        if not isinstance(items, list):
            return [], "清单里没有 capabilities 列表"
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
        data = self._state()
        custom = str(data.get("catalogUrl") or "").strip()
        source = custom or DEFAULT_CATALOG
        entries, error = self._read_catalog(source)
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
                    "size": int(entry.get("size") or 0),
                    "minHost": str(entry.get("minHost") or ""),
                    "installed": local is not None,
                    "installedVersion": local["version"] if local else "",
                    "update": bool(local and _newer(version, local["version"])),
                    "url": str(entry.get("url") or ""),
                    "path": str(entry.get("path") or ""),
                    "sha256": str(entry.get("sha256") or ""),
                    "origin": str(entry.get("origin") or ""),
                }
            )
        # 装了但清单里没有的（本地侧载/清单换了源）也要列出来，否则删不掉。
        for cid, local in installed.items():
            if cid in seen:
                continue
            rows.append(
                {
                    "id": cid,
                    "name": local["name"],
                    "summary": local["summary"],
                    "version": local["version"],
                    "size": 0,
                    "minHost": local["minHost"],
                    "installed": True,
                    "installedVersion": local["version"],
                    "update": False,
                    "url": "",
                    "path": "",
                    "sha256": "",
                    "origin": "",
                    "orphan": True,
                }
            )
        return {
            "source": source,
            "custom": bool(custom),
            "error": error,
            "hostVersion": self.host_version,
            "capabilities": rows,
        }

    # ---------------------------------------------------------------- 安装

    def _entry(self, cap_id: str) -> dict[str, Any] | None:
        for row in self.catalog()["capabilities"]:
            if row["id"] == _safe_id(cap_id):
                return row
        return None

    def _fetch_zip(self, entry: Mapping[str, Any], dest: Path) -> Path:
        url = str(entry.get("url") or "")
        local = str(entry.get("path") or "")
        origin = str(entry.get("origin") or "")
        # 清单里的 url 常写成同目录的相对文件名，源在 http 上时要拼成完整地址。
        if url and not url.startswith(("http://", "https://")) and origin.startswith(("http://", "https://")):
            url = f"{origin.rstrip('/')}/{url.lstrip('/')}"
        if url.startswith(("http://", "https://")):
            with urllib.request.urlopen(url, timeout=120) as resp, dest.open("wb") as fh:  # noqa: S310
                shutil.copyfileobj(resp, fh)
            return dest
        candidate = url if url else local
        if not candidate:
            raise ValueError("清单里这一项既没有 url 也没有 path")
        path = Path(candidate)
        if not path.is_absolute():
            path = Path(str(entry.get("origin") or ".")) / path
        if not path.is_file():
            raise ValueError(f"找不到能力包：{path}")
        shutil.copyfile(path, dest)
        return dest

    def install(self, cap_id: str, *, entry: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """下载 → 校验 → 解到临时目录 → 换上去。失败不动现有目录。"""
        cid = _safe_id(cap_id)
        row = dict(entry or {}) if entry else (self._entry(cid) or {})
        if not row:
            raise ValueError(f"商店里没有这个能力：{cid}")
        min_host = str(row.get("minHost") or "")
        if min_host and _newer(min_host, self.host_version):
            raise ValueError(f"这个能力要求宿主 {min_host}，当前 {self.host_version}")

        staging = self.tmp_dir / f"{cid}-{int(time.time() * 1000)}"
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
                "source": str(row.get("origin") or row.get("url") or ""),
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
        cid = _safe_id(cap_id)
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
        """这只 Bot 视角的能力列表：装了的都列，带上启用状态与配置。"""
        data = self._state()
        per = (data.get("bots") or {}).get(str(bot_id)) or {}
        rows: list[dict[str, Any]] = []
        for cap in self.installed():
            cfg = dict(per.get(cap["id"]) or {})
            values = dict(cfg.get("values") or {})
            for param in cap["params"]:
                key = str(param.get("key") or "")
                if key and key not in values and "default" in param:
                    values[key] = param["default"]
            rows.append(
                {
                    **cap,
                    "enabled": bool(cfg.get("enabled")),
                    "values": values,
                    "outDir": str(cfg.get("outDir") or ""),
                    "lastRun": self._last_run(str(bot_id), cap["id"]),
                }
            )
        return rows

    def set_bot_cap(
        self,
        bot_id: str,
        cap_id: str,
        *,
        enabled: bool | None = None,
        values: Mapping[str, Any] | None = None,
        out_dir: str | None = None,
    ) -> dict[str, Any]:
        cid = _safe_id(cap_id)
        if self.manifest(cid) is None:
            raise KeyError(f"没有这个能力：{cid}")
        data = self._state()
        bots = data.setdefault("bots", {})
        per = bots.setdefault(str(bot_id), {})
        cfg = dict(per.get(cid) or {})
        if enabled is not None:
            cfg["enabled"] = bool(enabled)
        if values is not None:
            cfg["values"] = {str(k): v for k, v in dict(values).items()}
        if out_dir is not None:
            cfg["outDir"] = str(out_dir)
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
        installed = {row["id"]: row for row in self.installed()}
        for cid, cap in installed.items():
            enabled = bool((per.get(cid) or {}).get("enabled"))
            skill = Path(cap["skillDir"]) if cap["skillDir"] else None
            if enabled and skill is not None and skill.is_dir():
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

    # ---------------------------------------------------------------- 运行

    def _runs_of(self, bot_id: str, cap_id: str, limit: int = 10) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        if not self.runs_dir.is_dir():
            return rows
        for item in sorted(self.runs_dir.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
            status = item / "status.json"
            if not status.is_file():
                continue
            try:
                row = json.loads(status.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                continue
            if str(row.get("botId")) != bot_id or str(row.get("capId")) != cap_id:
                continue
            rows.append(row)
            if len(rows) >= limit:
                break
        return rows

    def _last_run(self, bot_id: str, cap_id: str) -> dict[str, Any] | None:
        rows = self._runs_of(bot_id, cap_id, 1)
        return rows[0] if rows else None

    def runs(self, *, bot_id: str = "", cap_id: str = "", limit: int = 30) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for item in sorted(self.runs_dir.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
            status = item / "status.json"
            if not status.is_file():
                continue
            try:
                row = json.loads(status.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                continue
            if bot_id and str(row.get("botId")) != bot_id:
                continue
            if cap_id and str(row.get("capId")) != cap_id:
                continue
            rows.append(row)
            if len(rows) >= limit:
                break
        return rows

    def _build_cmd(
        self,
        manifest: Mapping[str, Any],
        cap_path: Path,
        values: Mapping[str, Any],
        out_dir: Path,
        input_path: str,
    ) -> list[str]:
        spec = manifest.get("run")
        if not isinstance(spec, dict) or not spec.get("cmd"):
            raise ValueError("这个能力没有声明 run.cmd")
        python_exe = _resolve_python()
        if not python_exe:
            raise ValueError(
                "找不到 Python 解释器。装一个 3.10+ 并加进 PATH，"
                "或设环境变量 MULTIBOT_PYTHON 指向 python.exe"
            )
        table = {
            "python": python_exe,
            "dir": str(cap_path),
            "input": input_path,
            "out": str(out_dir),
        }
        for key, val in dict(values or {}).items():
            table[str(key)] = "" if val is None else str(val)
        out: list[str] = []
        for piece in spec["cmd"]:
            text = str(piece)
            for key, val in table.items():
                text = text.replace("{" + key + "}", val)
            out.append(text)
        return out

    def default_out_dir(self, cap_id: str) -> Path:
        return self.base.parent / "output" / _safe_id(cap_id)

    def run(
        self,
        bot_id: str,
        cap_id: str,
        *,
        input_path: str = "",
        values: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        cid = _safe_id(cap_id)
        manifest = self.manifest(cid)
        if manifest is None:
            raise KeyError(f"没有这个能力：{cid}")
        data = self._state()
        cfg = ((data.get("bots") or {}).get(str(bot_id)) or {}).get(cid) or {}
        if not cfg.get("enabled"):
            raise ValueError("这只 Bot 没有启用这个能力")

        merged = {str(k): v for k, v in dict(cfg.get("values") or {}).items()}
        for param in _list_of(manifest.get("params")):
            key = str(param.get("key") or "")
            if key and key not in merged and "default" in param:
                merged[key] = param["default"]
        for key, val in dict(values or {}).items():
            merged[str(key)] = val

        declared_inputs = _list_of(manifest.get("inputs"))
        first_input = str(declared_inputs[0].get("key") or "input") if declared_inputs else "input"
        if declared_inputs:
            if input_path:
                merged[first_input] = input_path
            elif not merged.get(first_input):
                raise ValueError(f"请先选择{declared_inputs[0].get('label') or '输入'}")

        out_raw = str(cfg.get("outDir") or "").strip()
        out_dir = Path(out_raw) if out_raw else self.default_out_dir(cid)
        out_dir.mkdir(parents=True, exist_ok=True)

        cap_path = self.cap_dir(cid)
        cmd = self._build_cmd(manifest, cap_path, merged, out_dir, str(merged.get(first_input) or ""))
        timeout = int((manifest.get("run") or {}).get("timeoutSec") or 3600)

        run_id = f"{cid}-{int(time.time() * 1000)}"
        run_dir = self.runs_dir / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        log_path = run_dir / "log.txt"
        status = {
            "runId": run_id,
            "capId": cid,
            "botId": str(bot_id),
            "state": "running",
            "startedAt": _now(),
            "endedAt": "",
            "exitCode": None,
            "outDir": str(out_dir),
            "cmd": cmd,
        }

        def write_status() -> None:
            (run_dir / "status.json").write_text(
                json.dumps(status, ensure_ascii=False, indent=2), encoding="utf-8"
            )

        write_status()
        env = dict(os.environ)
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        try:
            proc = subprocess.Popen(  # noqa: S603 - 命令来自能力自己的 manifest
                cmd,
                cwd=str(cap_path),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
            )
        except OSError as exc:
            status.update({"state": "failed", "endedAt": _now(), "reason": str(exc)})
            write_status()
            raise ValueError(f"启动失败：{exc}") from exc

        self._active[run_id] = proc
        status["pid"] = proc.pid
        write_status()

        def pump() -> None:
            started = time.monotonic()
            with log_path.open("a", encoding="utf-8") as fh:
                assert proc.stdout is not None
                for line in proc.stdout:
                    fh.write(line)
                    fh.flush()
                    if time.monotonic() - started > timeout:
                        status["reason"] = f"超过 {timeout}s 上限，已终止"
                        proc.kill()
                        break
            code = proc.wait()
            status["exitCode"] = code
            status["endedAt"] = _now()
            if status.get("state") == "canceled":
                pass
            elif status.get("reason"):
                status["state"] = "failed"
            else:
                status["state"] = "done" if code == 0 else "failed"
            self._active.pop(run_id, None)
            write_status()

        threading.Thread(target=pump, name=f"cap-{run_id}", daemon=True).start()
        return status

    def cancel(self, run_id: str) -> bool:
        proc = self._active.get(run_id)
        if proc is None:
            return False
        try:
            status_path = self.runs_dir / run_id / "status.json"
            if status_path.is_file():
                row = json.loads(status_path.read_text(encoding="utf-8"))
                row["state"] = "canceled"
                row["endedAt"] = _now()
                status_path.write_text(json.dumps(row, ensure_ascii=False, indent=2), encoding="utf-8")
            proc.terminate()
            return True
        except (OSError, json.JSONDecodeError):
            return False

    def log_of(self, run_id: str, tail: int = 4000) -> str:
        path = self.runs_dir / _safe_id(run_id) / "log.txt"
        if not path.is_file():
            return ""
        text = path.read_text(encoding="utf-8", errors="replace")
        return text[-tail:]

    # ---------------------------------------------------------------- 依赖

    def check_deps(self, cap_id: str) -> list[dict[str, Any]]:
        manifest = self.manifest(_safe_id(cap_id))
        if manifest is None:
            raise KeyError(f"没有这个能力：{cap_id}")
        rows: list[dict[str, Any]] = []
        for dep in _list_of(manifest.get("deps")):
            cmd = dep.get("check")
            ok = True
            detail = ""
            if isinstance(cmd, list) and cmd:
                # 依赖检查也认 {python} {dir}，否则没法在宿主自己的解释器里探包
                table = {"python": _resolve_python() or "python", "dir": str(self.cap_dir(_safe_id(cap_id)))}
                argv = []
                for piece in cmd:
                    text = str(piece)
                    for key, val in table.items():
                        text = text.replace("{" + key + "}", val)
                    argv.append(text)
                try:
                    proc = subprocess.run(
                        argv,
                        capture_output=True,
                        text=True,
                        timeout=20,
                        encoding="utf-8",
                        errors="replace",
                    )
                    ok = proc.returncode == 0
                    out = (proc.stdout or "").strip()
                    err = (proc.stderr or "").strip()
                    if ok:
                        lines = (out or err).splitlines()
                        detail = lines[0] if lines else ""
                    else:
                        # 失败时最后一行才是真正的错（"Traceback..." 那行没信息）
                        lines = (err or out).splitlines()
                        detail = lines[-1] if lines else ""
                except (OSError, subprocess.SubprocessError) as exc:
                    ok = False
                    detail = str(exc)
            rows.append(
                {
                    "id": str(dep.get("id") or ""),
                    "label": str(dep.get("label") or dep.get("id") or ""),
                    "ok": ok,
                    "detail": detail[:200],
                    "hint": str(dep.get("hint") or ""),
                }
            )
        return rows


# -------------------------------------------------------------------- 工具


def _safe_id(text: str) -> str:
    keep = [ch for ch in str(text or "") if ch.isalnum() or ch in "-_."]
    return "".join(keep)[:64]


def _list_of(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [dict(item) for item in value if isinstance(item, dict)]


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


def attach_capability_routes(
    app: Any,
    *,
    store: CapabilityStore,
    bot_store: Any = None,
    host_version: str = "",
) -> None:
    from fastapi.responses import JSONResponse

    def _bot_ok(bot_id: str) -> bool:
        if bot_store is None:
            return True
        return bot_store.get(bot_id) is not None

    @app.get("/capabilities", name="caps.list")
    def caps_list() -> dict[str, Any]:
        return {"ok": True, "capabilities": store.installed(), "hostVersion": store.host_version}

    @app.get("/capabilities/catalog", name="caps.catalog")
    def caps_catalog() -> dict[str, Any]:
        return {"ok": True, **store.catalog()}

    @app.post("/capabilities/catalog", name="caps.catalog.set")
    def caps_catalog_set(payload: dict[str, Any]) -> dict[str, Any]:
        source = str(payload.get("source") or "")
        store.set_catalog(source)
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
        cid = str(payload.get("id") or "")
        running = [row for row in store.runs(cap_id=cid, limit=5) if row.get("state") == "running"]
        if running:
            return JSONResponse(
                status_code=409,
                content={"ok": False, "reason": "这个能力还有任务在跑，先取消再卸载"},
            )
        return {"ok": True, **store.uninstall(cid)}

    @app.get("/capabilities/deps", name="caps.deps")
    def caps_deps(id: str) -> Any:
        try:
            return {"ok": True, "deps": store.check_deps(id)}
        except KeyError as exc:
            return JSONResponse(status_code=404, content={"ok": False, "reason": str(exc)})

    @app.get("/bots/{bot_id}/capabilities", name="caps.bot.list")
    def caps_bot_list(bot_id: str) -> dict[str, Any]:
        return {"ok": True, "capabilities": store.bot_caps(bot_id)}

    @app.post("/bots/{bot_id}/capabilities/{cap_id}", name="caps.bot.set")
    def caps_bot_set(bot_id: str, cap_id: str, payload: dict[str, Any]) -> Any:
        if not _bot_ok(bot_id):
            return JSONResponse(status_code=404, content={"ok": False, "reason": "没有这个 Bot"})
        enabled = payload.get("enabled")
        values = payload.get("values")
        out_dir = payload.get("outDir")
        try:
            result = store.set_bot_cap(
                bot_id,
                cap_id,
                enabled=None if enabled is None else bool(enabled),
                values=values if isinstance(values, dict) else None,
                out_dir=None if out_dir is None else str(out_dir),
            )
        except KeyError as exc:
            return JSONResponse(status_code=404, content={"ok": False, "reason": str(exc)})
        return {"ok": True, **result}

    @app.post("/capabilities/run", name="caps.run")
    def caps_run(payload: dict[str, Any]) -> Any:
        bot_id = str(payload.get("botId") or "")
        cap_id = str(payload.get("capId") or "")
        if not _bot_ok(bot_id):
            return JSONResponse(status_code=404, content={"ok": False, "reason": "没有这个 Bot"})
        try:
            status = store.run(
                bot_id,
                cap_id,
                input_path=str(payload.get("input") or ""),
                values=payload.get("values") if isinstance(payload.get("values"), dict) else None,
            )
        except (KeyError, ValueError) as exc:
            return JSONResponse(status_code=400, content={"ok": False, "reason": str(exc)})
        return {"ok": True, "run": status}

    @app.get("/capabilities/runs", name="caps.runs")
    def caps_runs(botId: str = "", capId: str = "", limit: int = 30) -> dict[str, Any]:
        return {"ok": True, "runs": store.runs(bot_id=botId, cap_id=capId, limit=limit)}

    @app.get("/capabilities/runs/{run_id}", name="caps.run.get")
    def caps_run_get(run_id: str) -> dict[str, Any]:
        rows = [row for row in store.runs(limit=500) if row.get("runId") == run_id]
        row = rows[0] if rows else None
        return {"ok": True, "run": row, "log": store.log_of(run_id) if row else ""}

    @app.post("/capabilities/runs/{run_id}/cancel", name="caps.run.cancel")
    def caps_run_cancel(run_id: str) -> dict[str, Any]:
        return {"ok": store.cancel(run_id)}

    @app.post("/capabilities/pick-folder", name="caps.pick_folder")
    def caps_pick_folder(payload: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True, "path": pick_folder(str(payload.get("title") or "选择产物文件夹"))}

    @app.post("/capabilities/pick-file", name="caps.pick_file")
    def caps_pick_file(payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "ok": True,
            "path": pick_file(
                str(payload.get("title") or "选择文件"),
                str(payload.get("accept") or ""),
            ),
        }

    @app.post("/capabilities/open-folder", name="caps.open_folder")
    def caps_open_folder(payload: dict[str, Any]) -> dict[str, Any]:
        return {"ok": open_folder(str(payload.get("path") or ""))}


def pick_folder(title: str = "选择文件夹") -> str:
    """调系统文件夹选择框；拿不到就回空串，前端退回手输。"""
    if os.name == "nt":
        script = (
            "Add-Type -AssemblyName System.Windows.Forms | Out-Null;"
            "$d = New-Object System.Windows.Forms.FolderBrowserDialog;"
            f"$d.Description = '{title}';"
            "$d.ShowNewFolderButton = $true;"
            "if ($d.ShowDialog() -eq 'OK') { $d.SelectedPath }"
        )
        try:
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-STA", "-Command", script],
                capture_output=True,
                text=True,
                timeout=180,
                encoding="utf-8",
                errors="replace",
            )
            return (proc.stdout or "").strip()
        except (OSError, subprocess.SubprocessError):
            return ""
    if sys.platform == "darwin":
        script = f'POSIX path of (choose folder with prompt "{title}")'
        try:
            proc = subprocess.run(
                ["osascript", "-e", script], capture_output=True, text=True, timeout=180
            )
            return (proc.stdout or "").strip()
        except (OSError, subprocess.SubprocessError):
            return ""
    return ""


def _file_filter(accept: str) -> str:
    """把 manifest 里的 accept（.mp4,.mov）翻成 WinForms 的 Filter 串。"""
    exts = [e.strip() for e in str(accept or "").replace(";", ",").split(",") if e.strip()]
    patterns = ";".join("*" + (e if e.startswith(".") else "." + e) for e in exts)
    if not patterns:
        return "所有文件|*.*"
    return f"支持的文件|{patterns}|所有文件|*.*"


def pick_file(title: str = "选择文件", accept: str = "") -> str:
    """系统选文件框；拿不到回空串，前端退回手输路径。"""
    if os.name == "nt":
        script = (
            "Add-Type -AssemblyName System.Windows.Forms | Out-Null;"
            "$d = New-Object System.Windows.Forms.OpenFileDialog;"
            f"$d.Title = '{title}';"
            f"$d.Filter = '{_file_filter(accept)}';"
            "if ($d.ShowDialog() -eq 'OK') { $d.FileName }"
        )
        try:
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-STA", "-Command", script],
                capture_output=True,
                text=True,
                timeout=180,
                encoding="utf-8",
                errors="replace",
            )
            return (proc.stdout or "").strip()
        except (OSError, subprocess.SubprocessError):
            return ""
    if sys.platform == "darwin":
        try:
            proc = subprocess.run(
                ["osascript", "-e", "POSIX path of (choose file)"],
                capture_output=True,
                text=True,
                timeout=180,
            )
            return (proc.stdout or "").strip()
        except (OSError, subprocess.SubprocessError):
            return ""
    return ""


def open_folder(path: str) -> bool:
    """在系统文件管理器里打开目录；目录不存在就先建出来。"""
    target = Path(str(path or "").strip())
    if not str(target):
        return False
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError:
        return False
    try:
        if os.name == "nt":
            os.startfile(str(target))  # type: ignore[attr-defined]  # noqa: S606
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(target)])  # noqa: S603,S607
        else:
            subprocess.Popen(["xdg-open", str(target)])  # noqa: S603,S607
        return True
    except (OSError, subprocess.SubprocessError):
        return False


__all__ = [
    "CAPABILITY_API",
    "CapabilityStore",
    "attach_capability_routes",
    "open_folder",
    "pick_file",
    "pick_folder",
]