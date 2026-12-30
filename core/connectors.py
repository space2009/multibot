# -*- coding: utf-8 -*-
"""连接器：只做「一条通的线」。

职责只有四件事：

1. **装**：把清单项落成 ``packages/conn-v2-<sha256>/``（``connector.json`` + ``skill/SKILL.md``）。
2. **判**：这条线该有的东西到位了没——程序在不在、CLI 自己说没说登录着、Key 齐不齐。
   **不做连通性探测**，也不替第三方发任何业务请求。
3. **授权**：cli 型帮它把登录命令跑起来（浏览器/二维码由 CLI 自己出），key 型把 Key 存进
   vault（Windows DPAPI）。登录态一律由 CLI 自己持久化、自己续期。
4. **注入**：把命令目录/Key/MCP 配置交到 worker 手上：环境变量 + PATH + 一份 ``mcp.json``。

明确不再做：动作清单、参数 schema、代发请求、代算签名、上游错误映射。
能力怎么用（命令长什么样、传什么参数）写在连接器自带的 ``skill/SKILL.md`` 里，引擎不解析。

两种形态：

    kind=cli   entry.cmd + auth.login/argv（点连接跑它）+ auth.status/argv（判登录）
    kind=mcp   entry.url + entry.headers（${VAR} 占位），auth.type=key 存那个 Key

清单读不到就退项目内 ``connectors/catalog.json``。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping

from core.remote import read_text as _read_remote

DEFAULT_CATALOG = "https://raw.githubusercontent.com/space2009/multibot/main/connectors/catalog.json"

# 包内只许这三样，多一个文件整包拒。
ALLOWED_TOP = ("connector.json", "bin", "skill")

KINDS = ("cli", "mcp")
AUTH_TYPES = ("cli", "key")

# 状态只有这四个 + 连接中；全部由本机事实推出，没有「人点一下就算连上」。
STATUSES = ("not_installed", "cli_missing", "installed", "connecting", "ready")

_URL_RE = re.compile(r"https?://[^\s\"'<>）)]+")
_QR_RE = re.compile(r'"?qr[_-]?image[_-]?path"?\s*[:=]\s*"?([^"\n,}]+)')
# 设备码授权类 CLI（即梦等）第一条命令只把授权链接和设备码给你，要拿码去跑第二条等确认
_DEVICE_CODE_RE = re.compile(r'"?device_?[Cc]ode"?\s*[:=]\s*"?([0-9a-zA-Z\-_]{8,})"')


def _no_window() -> dict[str, Any]:
    """Windows 上别给子进程弹黑框：npm 安装、CLI 登录、status 全在后台跑。"""
    if os.name != "nt":
        return {}
    info = subprocess.STARTUPINFO()
    info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    info.wShowWindow = 0  # SW_HIDE
    return {"startupinfo": info, "creationflags": subprocess.CREATE_NO_WINDOW}


def _spawn(exe: str, argv: list[str]) -> list[str]:
    """命令行的真实可执行体：Windows 上 .cmd/.bat 得交给 cmd /c 跑。

    npm 装的全局命令在 PATH 上是一个 .cmd 壳，CreateProcess 直接按名单找
    "doudian-open-cli" 会撞到同名的无扩展名脚本、跑不起来。这里统一收口。
    """
    if os.name == "nt" and Path(exe).suffix.lower() in (".cmd", ".bat"):
        comspec = os.environ.get("COMSPEC") or "cmd.exe"
        return [comspec, "/c", exe, *argv]
    return [exe, *argv]


def _json_body(text: str) -> dict[str, Any] | None:
    """CLI 的 stdout 里挑出那份 JSON；夹了日志也认。"""
    text = (text or "").strip()
    if not text:
        return None
    for chunk in (text, text[text.find("{"): text.rfind("}") + 1] if "{" in text else ""):
        if not chunk:
            continue
        try:
            body = json.loads(chunk)
        except ValueError:
            continue
        if isinstance(body, dict):
            return body
    return None


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _ver_tuple(text: str) -> tuple[int, ...]:
    parts: list[int] = []
    for piece in str(text or "").replace("-", ".").split("."):
        digits = "".join(ch for ch in piece if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts or [0])


def _newer(a: str, b: str) -> bool:
    return _ver_tuple(a) > _ver_tuple(b)


def _safe_id(text: str) -> str:
    keep = [ch for ch in str(text or "") if ch.isalnum() or ch in "-_."]
    return "".join(keep)[:96]


def _conn_id(text: str) -> str:
    """外部传进来的连接器 id：必须是一段安全目录名。"""
    raw = str(text or "").strip()
    cid = _safe_id(raw)
    if not cid or cid != raw or cid.startswith(".") or ".." in cid:
        raise ValueError(f"连接器 id 不合法：{text!r}")
    return cid


def _is_lark_conn(handle: str) -> bool:
    """是不是飞书那条（可能带 @版本 / :handle 后缀）。"""
    head = str(handle or "").split("@")[0].split(":")[0].strip().lower()
    return head in ("feishu", "lark")


# ------------------------------------------------------------------ 凭证封装


def _seal(text: str) -> dict[str, str]:
    raw = text.encode("utf-8")
    if os.name == "nt":
        try:
            return {"enc": "dpapi", "data": base64.b64encode(_dpapi(raw, protect=True)).decode("ascii")}
        except OSError:
            pass
    return {"enc": "b64", "data": base64.b64encode(raw).decode("ascii")}


def _unseal(blob: Mapping[str, Any]) -> str:
    enc = str(blob.get("enc") or "b64")
    data = base64.b64decode(str(blob.get("data") or ""))
    if enc == "dpapi":
        try:
            data = _dpapi(data, protect=False)
        except OSError:
            return ""
    return data.decode("utf-8", "replace")


def _dpapi(data: bytes, *, protect: bool) -> bytes:
    """ctypes 调 CryptProtectData / CryptUnprotectData，不引第三方库。"""
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    def _make(buf: bytes) -> tuple[Blob, Any]:
        buffer = ctypes.create_string_buffer(buf, len(buf))
        return Blob(len(buf), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char))), buffer

    src, _keep = _make(data)
    dst = Blob()
    crypt = ctypes.windll.crypt32
    kernel = ctypes.windll.kernel32
    fn = crypt.CryptProtectData if protect else crypt.CryptUnprotectData
    ok = fn(ctypes.byref(src), None, None, None, None, 0, ctypes.byref(dst))
    if not ok:
        raise OSError("DPAPI 调用失败")
    try:
        return ctypes.string_at(dst.pbData, dst.cbData)
    finally:
        kernel.LocalFree(dst.pbData)


# ------------------------------------------------------------------ 主体


class ConnectorStore:
    """连接器的安装、授权、注入、审计。宿主不关心连的是谁，也不替谁干活。"""

    def __init__(
        self,
        data_dir: str | Path,
        *,
        project_root: str | Path | None = None,
        catalog_url: str = "",
    ) -> None:
        base = Path(data_dir) / "connectors"
        base.mkdir(parents=True, exist_ok=True)
        self.base = base
        self.pkg_root = base / "packages"
        self.pkg_root.mkdir(parents=True, exist_ok=True)
        self.staging = base / "staging"
        self.staging.mkdir(parents=True, exist_ok=True)
        self.shim_dir = base / "shims"
        self.shim_dir.mkdir(parents=True, exist_ok=True)
        state_dir = base / "state"
        state_dir.mkdir(parents=True, exist_ok=True)
        self.state_path = state_dir / "connectors.json"
        self.grants_path = state_dir / "grants.json"
        self.audit_path = state_dir / "audit.jsonl"
        self.mcp_path = state_dir / "mcp.json"
        vault = base / "vault"
        vault.mkdir(parents=True, exist_ok=True)
        self.vault_path = vault / "accounts.json"
        self.project_root = Path(project_root) if project_root else None
        self.catalog_url = catalog_url or DEFAULT_CATALOG
        # 登录子进程活在内存里：进程一退就中断，不留半截。
        self._login: dict[str, dict[str, Any]] = {}
        # 一键连接的进度（装程序 → 登录），同样只在内存里。
        self._connect: dict[str, dict[str, Any]] = {}
        # CLI 的 status 结果缓存：列表一次要问七八条，不能每次都起进程。
        self._status_cache: dict[str, tuple[float, dict[str, Any] | None]] = {}
        # 已经交给系统浏览器打开过的链接：同一个链接只弹一次
        self._opened_url: dict[str, str] = {}
        # 「连上了」这一下要做的事，由宿主挂上来（飞书连上就接管对话入口）。
        # 这里只是留个钩子：连接器不关心谁在用它的登录态。
        self.on_ready: Any = None

    # ------------------------------------------------------------ 状态文件

    def _state(self) -> dict[str, Any]:
        if not self.state_path.is_file():
            return {"installed": {}, "accounts": {}, "shims": {}}
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {"installed": {}, "accounts": {}, "shims": {}}
        if not isinstance(data, dict):
            return {"installed": {}, "accounts": {}, "shims": {}}
        for key in ("installed", "accounts", "shims"):
            data.setdefault(key, {})
        return data

    def _save(self, data: dict[str, Any]) -> None:
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.state_path)

    # ------------------------------------------------------------ 凭证

    def _vault(self) -> dict[str, Any]:
        if not self.vault_path.is_file():
            return {}
        try:
            data = json.loads(self.vault_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {}
        return data if isinstance(data, dict) else {}

    def _save_vault(self, data: dict[str, Any]) -> None:
        tmp = self.vault_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.vault_path)

    def secrets(self, cid: str) -> dict[str, str]:
        """取某个连接器存的 Key（明文）；只在进程内用，不往外发。"""
        blob = self._vault().get(_conn_id(cid))
        if not isinstance(blob, dict):
            return {}
        try:
            return json.loads(_unseal(blob) or "{}")
        except json.JSONDecodeError:
            return {}

    # ------------------------------------------------------------ 包

    def pkg_dir(self, cid: str) -> Path | None:
        row = self._state()["installed"].get(_conn_id(cid))
        key = str((row or {}).get("packageKey") or "")
        if not key:
            return None
        path = self.pkg_root / _safe_id(key)
        return path if path.is_dir() else None

    def manifest(self, cid: str) -> dict[str, Any] | None:
        path = self.pkg_dir(cid)
        if path is None:
            return None
        file = path / "connector.json"
        if not file.is_file():
            return None
        try:
            data = json.loads(file.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return None
        if not isinstance(data, dict) or str(data.get("id") or "") != _conn_id(cid):
            return None
        return data

    def installed(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for cid in sorted(self._state()["installed"]):
            manifest = self.manifest(cid)
            if manifest is None:
                continue
            rows.append(
                {
                    "id": cid,
                    "name": str(manifest.get("name") or cid),
                    "version": str(manifest.get("version") or "0.0.0"),
                    "summary": str(manifest.get("summary") or ""),
                    "kind": str(manifest.get("kind") or "cli"),
                }
            )
        return rows

    def skill_path(self, cid: str) -> Path | None:
        """连接器自带的能力说明：在包里，引擎不解析、只交出路径。"""
        path = self.pkg_dir(cid)
        if path is None:
            return None
        file = path / "skill" / "SKILL.md"
        return file if file.is_file() else None

    def skill_text(self, cid: str) -> str:
        file = self.skill_path(cid)
        if file is None:
            return ""
        try:
            return file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    # ------------------------------------------------------------ 清单

    def _read_catalog(self) -> tuple[list[dict[str, Any]], str]:
        errors: list[str] = []
        for source in self._catalog_sources():
            try:
                if source.startswith(("http://", "https://")):
                    raw = _read_remote(source, timeout=20)
                else:
                    raw = Path(source).read_text(encoding="utf-8")
                data = json.loads(raw)
            except (OSError, ValueError) as exc:
                errors.append(f"{source}：{exc}")
                continue
            items = data.get("connectors") if isinstance(data, dict) else None
            if not isinstance(items, list):
                errors.append(f"{source}：没有 connectors 列表")
                continue
            origin = source.rsplit("/", 1)[0]
            rows: list[dict[str, Any]] = []
            for item in items:
                if not isinstance(item, dict) or not item.get("id"):
                    continue
                row = dict(item)
                row["id"] = _conn_id(str(row["id"]))
                row["origin"] = origin
                rows.append(row)
            return rows, ""
        return [], "清单读取失败：" + "；".join(errors)

    def _catalog_sources(self) -> list[str]:
        sources = [self.catalog_url]
        if self.project_root:
            local = self.project_root / "connectors" / "catalog.json"
            if local.is_file():
                sources.append(str(local))
        return sources

    def catalog(self) -> dict[str, Any]:
        entries, error = self._read_catalog()
        installed = {row["id"]: row for row in self.installed()}
        seen: set[str] = set()
        rows: list[dict[str, Any]] = []
        for entry in entries:
            cid = entry["id"]
            seen.add(cid)
            rows.append(self._public(entry, installed.get(cid)))
        for cid, local in installed.items():
            if cid in seen:
                continue
            rows.append(self._public({"id": cid}, local, orphan=True))
        return {"error": error, "connectors": rows}

    def _public(
        self,
        entry: Mapping[str, Any],
        local: Mapping[str, Any] | None,
        *,
        orphan: bool = False,
    ) -> dict[str, Any]:
        cid = _conn_id(entry["id"])
        manifest = self.manifest(cid) or {}
        if not manifest and isinstance(entry.get("manifest"), dict):
            manifest = dict(entry["manifest"])
        version = str(entry.get("version") or manifest.get("version") or "0.0.0")
        installed_version = str((local or {}).get("version") or "")
        account = self._state()["accounts"].get(cid) or {}
        auth = manifest.get("auth") or {}
        fields = [
            {"key": str((f or {}).get("key") or ""), "label": str((f or {}).get("label") or "")}
            for f in (auth.get("fields") or [])
        ]
        package_key = str(((self._state()["installed"].get(cid) if local else None) or {}).get("packageKey") or "")
        state = self.status(cid)
        return {
            "id": cid,
            "name": str(entry.get("name") or local_name(local) or manifest.get("name") or cid),
            "summary": str(entry.get("summary") or manifest.get("summary") or ""),
            "version": version,
            "kind": str(entry.get("kind") or manifest.get("kind") or "cli"),
            "installed": local is not None,
            "installedVersion": installed_version,
            "update": bool(local and _newer(version, installed_version)),
            "status": state,
            "authType": str(auth.get("type") or "none"),
            "authHint": str(auth.get("hint") or ""),
            "authFields": fields,
            "accountLabel": str(account.get("label") or ""),
            "packageKey": package_key,
            "runtime": self._runtime(manifest),
            "hasSkill": bool(local and self.skill_path(cid)),
            "mcp": str((manifest.get("entry") or {}).get("url") or ""),
            "usable": self.usable(state),
            "orphan": orphan,
        }

    # ------------------------------------------------------------ 状态

    def _runtime(self, manifest: Mapping[str, Any]) -> dict[str, Any]:
        """cli 型到底能不能落地跑：命令在不在本机。"""
        if str(manifest.get("kind") or "") != "cli":
            return {}
        entry = manifest.get("entry") or {}
        cmd = str(entry.get("cmd") or "")
        pkg = self.pkg_dir(_conn_id(str(manifest.get("id") or "")))
        found = ""
        if cmd and not entry.get("external") and pkg is not None:
            inside = pkg / cmd
            found = str(inside) if inside.is_file() else ""
        if not found and cmd:
            found = shutil.which(cmd) or ""
        return {
            "cmd": cmd,
            "external": bool(entry.get("external")),
            "path": found,
            "found": bool(found),
        }

    def _login_alive(self, cid: str) -> bool:
        slot = self._login.get(cid) or {}
        proc = slot.get("proc")
        return bool(proc is not None and proc.poll() is None)

    def _status_json(self, cid: str, manifest: Mapping[str, Any] | None = None) -> dict[str, Any] | None:
        """跑一次 status 命令，把 CLI 自报的那份 JSON 原样拿回来（20 秒内复用）。

        一次连接流程里要问好几遍，别拿子进程当探针反复起。没有 JSON 的 CLI
        就按退出码包成同一份形状，下游不用分叉。
        """
        manifest = manifest or self.manifest(cid)
        if manifest is None:
            return None
        auth = manifest.get("auth") or {}
        spec = auth.get("status") or {}
        argv = [str(a) for a in (spec.get("argv") or [])]
        if not argv:
            return None
        key = _conn_id(cid)
        now = time.time()
        hit = self._status_cache.get(key)
        if hit and now - hit[0] < 20:
            return hit[1]
        entry = manifest.get("entry") or {}
        base = str(spec.get("cmd") or entry.get("cmd") or "")
        exe = shutil.which(base) or base
        body: dict[str, Any] | None = None
        try:
            proc = subprocess.run(  # noqa: S603 - 命令来自清单，不是用户输入拼出来的
                _spawn(exe, argv),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=25,
                stdin=subprocess.DEVNULL,
                **_no_window(),
            )
            body = _json_body(proc.stdout or "") or _json_body(proc.stderr or "")
            if body is None:
                body = {"ok": proc.returncode == 0, "exit": proc.returncode}
        except (OSError, subprocess.SubprocessError):
            body = None
        self._status_cache[key] = (now, body)
        return body

    def cli_logged_in(self, cid: str, manifest: Mapping[str, Any] | None = None) -> bool | None:
        """问 CLI 自己「登录着没」。清单没声明 status 命令就回 None（不知道）。"""
        manifest = manifest or self.manifest(cid)
        if manifest is None:
            return None
        spec = (manifest.get("auth") or {}).get("status") or {}
        if not [a for a in (spec.get("argv") or [])]:
            return None
        body = self._status_json(cid, manifest)
        if not isinstance(body, dict):
            return False
        # 清单点名了要看哪个字段（如飞书的 identities.user.status）就只认它，
        # 否则「机器人身份就绪、用户还没授权」会被当成已登录。
        expect = spec.get("expect")
        if isinstance(expect, dict) and expect.get("path"):
            got: Any = body
            for part in str(expect["path"]).split("."):
                got = got.get(part) if isinstance(got, dict) else None
            return str(got or "") == str(expect.get("equals") or "ready")
        # 有 JSON 就按它自报的字段判，别拿退出码猜：抖店这类 CLI 未登录也退出 0。
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        for holder in (data, body):
            value = holder.get("authenticated")
            if isinstance(value, bool):
                return value
        identity = body.get("identity")
        if isinstance(identity, dict) and identity.get("kind"):
            return True
        return bool(body.get("ok", True))

    @staticmethod
    def _step_argv(manifest: Mapping[str, Any] | None, which: str) -> list[str]:
        """auth.setup / auth.login 声明的命令，拼成 [可执行命令, *参数]；没声明就空。"""
        if manifest is None:
            return []
        auth = manifest.get("auth") or {}
        spec = auth.get(which) or {}
        argv = [str(a) for a in (spec.get("argv") or [])]
        if not argv:
            return []
        base = str(spec.get("cmd") or (manifest.get("entry") or {}).get("cmd") or "")
        return [base, *argv] if base else argv

    @staticmethod
    def _wait_argv(manifest: Mapping[str, Any] | None, device_code: str) -> list[str]:
        """auth.wait 声明的「拿设备码去确认授权」的第二条命令；没声明/没设备码就空。"""
        if manifest is None or not device_code:
            return []
        spec = (manifest.get("auth") or {}).get("wait") or {}
        argv = [str(a).replace("{device_code}", device_code) for a in (spec.get("argv") or [])]
        if not argv:
            return []
        base = str(spec.get("cmd") or (manifest.get("entry") or {}).get("cmd") or "")
        return [base, *argv] if base else argv

    @staticmethod
    def _needs_setup(body: Mapping[str, Any] | None) -> bool:
        """CLI 报的是配置类错误（比如 lark-cli 还没配置应用）→ 登录之前得先跑它的初始化。"""
        if not isinstance(body, dict) or body.get("ok") is True:
            return False
        err = body.get("error") if isinstance(body.get("error"), dict) else {}
        if str(err.get("type") or "").lower() in ("config", "config_missing", "unconfigured"):
            return True
        text = f"{err.get('subtype') or ''} {err.get('message') or ''}".lower()
        return "not configured" in text or "not_configured" in text or "未配置" in text

    @staticmethod
    def _cli_reason(body: Mapping[str, Any] | None, tail: str = "") -> str:
        """把 CLI 自报的原因翻成一句人能读的话：先看 JSON 的 hint/message，再看输出尾巴。"""
        if not isinstance(body, dict):
            body = _json_body(tail) or {}
        err = body.get("error") if isinstance(body.get("error"), dict) else {}
        for key in ("hint", "message"):
            text = str(err.get(key) or "").strip()
            if text:
                return text
        for line in reversed(str(tail or "").splitlines()):
            text = line.strip().strip("│|")
            if len(text) < 6 or _URL_RE.search(text):
                continue
            if sum(ch in "█▀▄ " for ch in text) > len(text) * 0.3:  # 二维码方块行
                continue
            return text[:200]
        return ""

    def status(self, cid: str) -> str:
        """not_installed / cli_missing / installed / connecting / ready。

        ready 只由本机事实产生：程序在 + CLI 自报登录着（或没声明 status、只能按程序在算）
        / key 型则是声明的字段都齐了。
        """
        handle = _conn_id(cid)
        if str((self._connect.get(handle) or {}).get("stage") or "") in ("start", "pack", "install"):
            return "connecting"
        manifest = self.manifest(handle)
        if manifest is None:
            return "not_installed"
        runtime = self._runtime(manifest)
        if runtime and not runtime.get("found"):
            return "cli_missing"
        if self._login_alive(handle):
            return "connecting"
        auth = manifest.get("auth") or {}
        auth_type = str(auth.get("type") or "cli")
        if auth_type == "key":
            declared = [str((f or {}).get("key") or "") for f in (auth.get("fields") or [])]
            stored = self.secrets(handle)
            return "ready" if declared and all(stored.get(k) for k in declared) else "installed"
        logged = self.cli_logged_in(handle, manifest)
        if logged is None:
            return "ready"  # 没声明 status：程序在就算能用，实话是「不知道」
        return "ready" if logged else "installed"

    @staticmethod
    def usable(status: str) -> bool:
        return status in ("ready", "connecting")

    def invalidate(self, cid: str) -> None:
        self._status_cache.pop(_conn_id(cid), None)

    # ------------------------------------------------------------ 安装

    def install(self, cid: str) -> dict[str, Any]:
        """校验 → 解到 staging → 换上去 → 写 shim。失败不动现有目录。"""
        handle = _conn_id(cid)
        raw = None
        for row in self._read_catalog()[0]:
            if row["id"] == handle:
                raw = row
                break
        if raw is None:
            raise ValueError(f"清单里没有这个连接器：{handle}")

        staging = self.staging / f"{handle}-{int(time.time() * 1000)}"
        staging.mkdir(parents=True, exist_ok=True)
        archive = self.staging / f"{handle}.zip"
        try:
            payload = self._materialize(raw, staging, archive)
            manifest = self._validate(payload, handle)
            key = "conn-v2-" + _sha256_file_from_dir(payload)
            target = self.pkg_root / key
            if not target.exists():
                shutil.copytree(payload, target)
            (target / ".ready").write_text("ready", encoding="utf-8")
            (target / "install.json").write_text(
                json.dumps(
                    {"declared_version": str(manifest.get("version") or "0.0.0"), "package_key": key,
                     "kind": str(manifest.get("kind") or "cli")},
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            data = self._state()
            previous = data["installed"].get(handle) or {}
            data["installed"][handle] = {
                "version": str(manifest.get("version") or "0.0.0"),
                "packageKey": key,
                "installedAt": _now(),
                "kind": str(manifest.get("kind") or "cli"),
            }
            self._save(data)
            self._write_shim(handle, manifest)
            old = str(previous.get("packageKey") or "")
            if old and old != key:
                shutil.rmtree(self.pkg_root / _safe_id(old), ignore_errors=True)
            self.invalidate(handle)
            self._audit(handle, "install", "ok")
            return self.manifest(handle) or {}
        finally:
            shutil.rmtree(staging, ignore_errors=True)
            archive.unlink(missing_ok=True)

    def _materialize(self, entry: Mapping[str, Any], staging: Path, archive: Path) -> Path:
        """落成一份包目录：内联清单直接写（含 skill 正文）；远端包下载 + 校验 + 解开。"""
        inline = entry.get("manifest")
        if isinstance(inline, dict):
            payload = staging / "unpack"
            payload.mkdir(parents=True, exist_ok=True)
            body = {k: v for k, v in inline.items() if k != "skill"}
            (payload / "connector.json").write_text(
                json.dumps(body, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            skill = inline.get("skill")
            if isinstance(skill, str) and skill.strip():
                (payload / "skill").mkdir(parents=True, exist_ok=True)
                (payload / "skill" / "SKILL.md").write_text(skill, encoding="utf-8")
            elif inline.get("skillUrl"):
                with urllib.request.urlopen(str(inline["skillUrl"]), timeout=60) as resp:  # noqa: S310
                    text = resp.read().decode("utf-8", "replace")
                (payload / "skill").mkdir(parents=True, exist_ok=True)
                (payload / "skill" / "SKILL.md").write_text(text, encoding="utf-8")
            return payload

        url = str(entry.get("url") or "")
        origin = str(entry.get("origin") or "")
        if url and not url.startswith(("http://", "https://", "file://")):
            url = f"{origin.rstrip('/')}/{url.lstrip('/')}"
        if not url.startswith(("http://", "https://", "file://")):
            raise ValueError("清单里这一项没有可用的下载地址")
        with urllib.request.urlopen(url, timeout=120) as resp, archive.open("wb") as fh:  # noqa: S310
            shutil.copyfileobj(resp, fh)
        want = str(entry.get("sha256") or "").lower()
        if want and _sha256_file(archive) != want:
            raise ValueError("连接器包校验失败（sha256 不匹配）")
        unpack = staging / "unpack"
        with zipfile.ZipFile(archive) as zf:
            zf.extractall(unpack)
        root = _find_package_root(unpack)
        if root is None:
            raise ValueError("连接器包里没有 connector.json")
        return root

    def _validate(self, payload: Path, cid: str) -> dict[str, Any]:
        """包内只许三样；manifest 必填字段齐；entry 不许指到包外。"""
        extra = [p.name for p in payload.iterdir() if p.name not in ALLOWED_TOP and p.name != ".ready"]
        if extra:
            raise ValueError(f"连接器包里有多余文件：{', '.join(sorted(extra))}")
        file = payload / "connector.json"
        try:
            manifest = json.loads(file.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            raise ValueError(f"connector.json 读不出来：{exc}") from exc
        if not isinstance(manifest, dict):
            raise ValueError("connector.json 不是对象")
        if str(manifest.get("id") or "") != cid:
            raise ValueError(f"连接器包型号不符：包内 id 是 {manifest.get('id')}")
        kind = str(manifest.get("kind") or "")
        if kind not in KINDS:
            raise ValueError(f"kind 只能是 {KINDS}：{kind!r}")
        auth_type = str((manifest.get("auth") or {}).get("type") or "")
        if auth_type not in AUTH_TYPES:
            raise ValueError(f"auth.type 只能是 {AUTH_TYPES}：{auth_type!r}")
        entry = manifest.get("entry")
        if not isinstance(entry, dict):
            raise ValueError("缺少 entry")
        if kind == "cli":
            cmd = str(entry.get("cmd") or "")
            if not cmd:
                raise ValueError("cli 型必须写 entry.cmd")
            if not entry.get("external") and not _inside(payload, cmd):
                raise ValueError(f"entry.cmd 指到包外了：{cmd}")
        if kind == "mcp" and not str(entry.get("url") or ""):
            raise ValueError("mcp 型必须写 entry.url")
        if auth_type == "key" and not (manifest.get("auth") or {}).get("fields"):
            raise ValueError("key 型必须声明 auth.fields")
        return manifest

    def remove(self, cid: str) -> dict[str, Any]:
        handle = _conn_id(cid)
        self.login_cancel(handle)
        data = self._state()
        row = data["installed"].pop(handle, None)
        if row is None:
            raise KeyError(f"没有装这个连接器：{handle}")
        data["accounts"].pop(handle, None)
        shim = data["shims"].pop(handle, {}) or {}
        self._save(data)
        vault = self._vault()
        if vault.pop(handle, None) is not None:
            self._save_vault(vault)
        key = str((row or {}).get("packageKey") or "")
        if key:
            shutil.rmtree(self.pkg_root / _safe_id(key), ignore_errors=True)
        name = str(shim.get("name") or "")
        if name:
            for suffix in (".cmd", ".ps1", ""):
                (self.shim_dir / f"{_safe_id(name)}{suffix}").unlink(missing_ok=True)
        self.invalidate(handle)
        self._audit(handle, "remove", "ok")
        return {"ok": True, "id": handle}

    # ------------------------------------------------------------ shim

    def _write_shim(self, cid: str, manifest: Mapping[str, Any]) -> str:
        """写一条 PATH 上的启动器。外部命令（external）不必包，直接用现成的。"""
        if str(manifest.get("kind") or "") != "cli":
            return ""
        entry = manifest.get("entry") or {}
        if entry.get("external"):
            return ""
        path = self.pkg_dir(cid)
        if path is None:
            return ""
        name = _safe_id(str(entry.get("shim") or manifest.get("id") or cid))
        if not name:
            return ""
        cmd = str(entry.get("cmd") or "")
        prefix = f'"{path / "bin"}"' if (path / "bin").is_dir() else ""
        win_line = 'set "PATH=' + (prefix + ';' if prefix else "") + '%PATH%"'
        cmd_text = f"@echo off\r\nsetlocal\r\n{win_line}\r\n\"{path / cmd}\" %*\r\n"
        ps1_text = (
            "$ErrorActionPreference='Stop'\n"
            + ("$env:PATH = '" + str(path / "bin") + ";' + $env:PATH\n" if prefix else "")
            + f"& \"{path / cmd}\" @args\n"
            + "exit $LASTEXITCODE\n"
        )
        sh_text = (
            "#!/bin/sh\n"
            + (f'PATH="{path / "bin"}:$PATH"\nexport PATH\n' if prefix else "")
            + f'exec "{path / cmd}" "$@"\n'
        )
        (self.shim_dir / f"{name}.cmd").write_text(cmd_text, encoding="utf-8")
        (self.shim_dir / f"{name}.ps1").write_text(ps1_text, encoding="utf-8")
        (self.shim_dir / name).write_text(sh_text, encoding="utf-8")
        data = self._state()
        data["shims"][cid] = {
            "name": name,
            "packageKey": str((data["installed"].get(cid) or {}).get("packageKey") or ""),
            "path": str(self.shim_dir),
        }
        self._save(data)
        return name

    def shim_path(self, cid: str) -> str:
        row = self._state()["shims"].get(_conn_id(cid)) or {}
        return str(row.get("path") or "")

    # ------------------------------------------------------------ 授权
    #
    # 只有两种，都是真的：
    #   key：Key 存 vault → ready（对不对由第一次真用时的上游原文说话）
    #   cli：跑它自己的登录命令（浏览器/二维码它自己出），登完问一次 status

    def auth_key(
        self,
        cid: str,
        fields: Mapping[str, Any] | None = None,
        *,
        label: str = "",
    ) -> dict[str, Any]:
        handle = _conn_id(cid)
        manifest = self.manifest(handle)
        if manifest is None:
            raise KeyError(f"没有装这个连接器：{handle}")
        auth = manifest.get("auth") or {}
        if str(auth.get("type") or "") != "key":
            raise ValueError(f"「{handle}」是 {auth.get('type') or 'cli'} 型，不用填 Key：去它自己的客户端登录")
        declared = [str((f or {}).get("key") or "") for f in (auth.get("fields") or [])]
        base = dict(self.secrets(handle))
        base.update({k: str(v) for k, v in (fields or {}).items() if str(v).strip()})
        missing = [k for k in declared if not base.get(k)]
        if missing:
            raise ValueError(f"缺少字段：{', '.join(missing)}")
        vault = self._vault()
        vault[handle] = _seal(json.dumps(base, ensure_ascii=False))
        self._save_vault(vault)

        data = self._state()
        account = data["accounts"].setdefault(handle, {})
        account.update(
            {
                "credentialAt": _now(),
                "label": label or account.get("label") or "",
                "fields": {k: "已保存" for k in base if k in declared},
            }
        )
        account.pop("lastError", None)
        self._save(data)
        self.invalidate(handle)
        self._audit(handle, "auth", "ok")
        return {"ok": True, "id": handle, "status": self.status(handle)}

    def auth_clear(self, cid: str) -> dict[str, Any]:
        handle = _conn_id(cid)
        self.login_cancel(handle)
        data = self._state()
        data["accounts"].pop(handle, None)
        self._save(data)
        vault = self._vault()
        if vault.pop(handle, None) is not None:
            self._save_vault(vault)
        self.invalidate(handle)
        self._audit(handle, "auth.clear", "ok")
        return {"ok": True, "id": handle, "status": self.status(handle)}

    def login_argv(self, cid: str, manifest: Mapping[str, Any] | None = None) -> list[str]:
        manifest = manifest or self.manifest(cid)
        if manifest is None:
            raise KeyError(f"没有装这个连接器：{cid}")
        if str((manifest.get("auth") or {}).get("type") or "") != "cli":
            raise ValueError("这条是填 Key 的，不跑登录命令")
        return self._step_argv(manifest, "login")

    def login_start(self, cid: str) -> dict[str, Any]:
        """点「连接」：把 CLI 自己的登录命令跑起来。浏览器/二维码由它自己出。"""
        handle = _conn_id(cid)
        manifest = self.manifest(handle)
        if manifest is None:
            raise KeyError(f"没有装这个连接器：{handle}")
        if not self._step_argv(manifest, "login"):
            raise ValueError(
                "这条连接器没有可自动执行的登录命令：按详情里的提示在它自己的客户端登录，"
                "登录完回这里点「检查」"
            )
        return self._start_step(handle, manifest, "login")

    def _start_step(self, handle: str, manifest: Mapping[str, Any], which: str) -> dict[str, Any]:
        """起一个 CLI 步骤：setup = 先把它自己的应用配置初始化，login = 用户授权。

        两者机制一样：进程在后台跑、把链接/二维码抓出来给人点，跑完再问 status。
        """
        argv = self._step_argv(manifest, which)
        if not argv:
            raise ValueError("这条连接器没声明这一步的命令")
        label = "初始化命令" if which == "setup" else "登录命令"
        exe = shutil.which(argv[0])
        if not exe:
            raise ValueError(f"本机找不到命令 {argv[0]}，先把它装上")
        self.login_cancel(handle)
        # 有的 CLI 在 Agent 上下文里会直接拒绝初始化（lark-cli 见到 OPENCLAW_HOME/HERMES_HOME 就拒），
        # 这里连的是用户自己桌面上的账号，不该继承那两个变量。
        env = dict(os.environ)
        if which == "setup":
            for key in ("OPENCLAW_HOME", "HERMES_HOME"):
                env.pop(key, None)
        try:
            proc = subprocess.Popen(  # noqa: S603 - 命令来自清单
                _spawn(exe, argv[1:]),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                cwd=str(Path.home()),
                env=env,
                **_no_window(),
            )
        except OSError as exc:
            raise ValueError(f"起不了{label}：{exc}") from exc

        slot: dict[str, Any] = {"proc": proc, "argv": argv, "step": which, "lines": [], "at": _now()}

        def _pump() -> None:
            try:
                assert proc.stdout is not None
                for line in proc.stdout:
                    slot["lines"].append(line.rstrip())
                    del slot["lines"][:-80]
            except Exception:  # noqa: BLE001 - 读流失败就算了，状态另有来源
                pass

        threading.Thread(target=_pump, daemon=True, name=f"conn-{which}-{handle}").start()
        self._login[handle] = slot
        self._audit(handle, "login" if which == "login" else "setup", "started")

        url = ""
        deadline = time.time() + 6
        while time.time() < deadline and not url:
            url = _find_url(slot["lines"])
            if proc.poll() is not None:
                break
            time.sleep(0.2)
        self._mark_opened(handle, url)
        return {
            "ok": True,
            "id": handle,
            "status": self.status(handle),
            "argv": argv,
            "step": which,
            "url": url,
            "qr": _find_qr(slot["lines"]),
            "tail": "\n".join(slot["lines"][-10:]),
        }

    def _mark_opened(self, handle: str, url: str) -> None:
        """拿到新链接就交给系统浏览器打开一次。前端 window.open 在壳里不一定被放行，
        这条是确定的：直接让操作系统按默认浏览器打开。"""
        if not url or self._opened_url.get(handle) == url:
            return
        self._opened_url[handle] = url
        open_url(url)

    def login_poll(self, cid: str) -> dict[str, Any]:
        handle = _conn_id(cid)
        slot = self._login.get(handle) or {}
        proc = slot.get("proc")
        if proc is not None and proc.poll() is None:
            return {
                "ok": True,
                "id": handle,
                "status": "connecting",
                "url": _find_url(slot.get("lines") or []),
                "qr": _find_qr(slot.get("lines") or []),
                "tail": "\n".join((slot.get("lines") or [])[-6:]),
            }
        # 登录命令跑完了。有的 CLI 只把授权链接和设备码交出来就退出（即梦这类），
        # 真正等确认的是第二条命令：拿设备码去 auth wait，不然状态永远停在未登录。
        wait = slot.get("wait_proc")
        if slot and wait is None:
            manifest = self.manifest(handle)
            wait = self._start_wait(handle, manifest, slot)
        if wait is not None and wait.poll() is None:
            manifest = self.manifest(handle) or {}
            limit = float(((manifest.get("auth") or {}).get("wait") or {}).get("timeout") or 300)
            if time.time() - float(slot.get("wait_at") or 0) > limit:
                self.login_cancel(handle)
                self.invalidate(handle)
                return {
                    "ok": True,
                    "id": handle,
                    "status": self.status(handle),
                    "tail": "\n".join((slot.get("lines") or [])[-6:]),
                }
            return {
                "ok": True,
                "id": handle,
                "status": "connecting",
                "url": _find_url(slot.get("lines") or []),
                "qr": _find_qr(slot.get("lines") or []),
                "tail": "\n".join((slot.get("lines") or [])[-6:]),
            }
        # 进程已经退出：登录成没成，问 CLI 自己
        self._login.pop(handle, None)
        self.invalidate(handle)
        state = self.status(handle)
        self._audit(handle, "login" if slot.get("step") != "setup" else "setup",
                    "ready" if state == "ready" else "exited")
        return {
            "ok": True,
            "id": handle,
            "status": state,
            "tail": "\n".join((slot.get("lines") or [])[-6:]),
        }

    def _start_wait(self, handle: str, manifest: Mapping[str, Any] | None, slot: dict[str, Any]):
        """登录命令只给了设备码时，补一条「拿码去等确认」的命令；没声明就什么都不做。"""
        argv = self._wait_argv(manifest, _find_device_code(slot.get("lines") or []))
        if not argv:
            return None
        exe = shutil.which(argv[0]) or argv[0]
        try:
            proc = subprocess.Popen(  # noqa: S603 - 命令来自清单
                _spawn(exe, argv[1:]),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                cwd=str(Path.home()),
                **_no_window(),
            )
        except OSError:
            return None

        def _pump() -> None:
            try:
                assert proc.stdout is not None
                for line in proc.stdout:
                    slot["lines"].append(line.rstrip())
                    del slot["lines"][:-80]
            except Exception:  # noqa: BLE001 - 读流失败就算了，状态另有来源
                pass

        threading.Thread(target=_pump, daemon=True, name=f"conn-wait-{handle}").start()
        slot["wait_proc"] = proc
        slot["wait_at"] = time.time()
        self._audit(handle, "login.wait", "started")
        return proc

    def login_cancel(self, cid: str) -> None:
        slot = self._login.pop(_conn_id(cid), None)
        for key in ("proc", "wait_proc"):
            proc = (slot or {}).get(key)
            if proc is None or proc.poll() is not None:
                continue
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:  # noqa: BLE001 - 已经结束了就算了
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass

    # ------------------------------------------------------------ 一键连接
    #
    # 界面上只有「连接」一个按钮，这条链自己走完：落包 → 缺程序就按连接器声明的
    # 官方安装命令装 → 跑它自己的登录 → 轮询到登录态。人只在浏览器/扫码里点一下。

    def _program_missing(self, manifest: Mapping[str, Any]) -> bool:
        runtime = self._runtime(manifest)
        return bool(runtime) and not runtime.get("found")

    def _install_spec(self, manifest: Mapping[str, Any]) -> dict[str, Any]:
        return dict(((manifest.get("entry") or {}).get("install") or {}))

    def _run_install(self, manifest: Mapping[str, Any], slot: dict[str, Any]) -> bool:
        """按连接器自己声明的官方方式装它的 CLI；输出收进 slot["tail"] 供界面显示。"""
        spec = self._install_spec(manifest)
        kind = str(spec.get("kind") or "")
        argv: list[str] = []
        tmp = ""
        if kind == "npm":
            package = str(spec.get("package") or "")
            npm = shutil.which("npm.cmd") or shutil.which("npm")
            if not package or not npm:
                slot["error"] = "本机没有 npm，装不了 " + (package or "这个命令")
                return False
            extra = [str(a) for a in (spec.get("args") or [])]
            if os.name == "nt":
                argv = ["cmd", "/c", npm, "install", "-g", package, *extra]
            else:
                argv = [npm, "install", "-g", package, *extra]
        elif kind == "npx":
            # 官方只给了 npx 跑一次的安装方式（如飞书 @larksuite/cli），照它来。
            package = str(spec.get("package") or "")
            npx = shutil.which("npx.cmd") or shutil.which("npx")
            if not package or not npx:
                slot["error"] = "本机没有 npx，装不了 " + (package or "这个命令")
                return False
            extra = [str(a) for a in (spec.get("args") or [])]
            if os.name == "nt":
                argv = ["cmd", "/c", npx, "-y", package, *extra]
            else:
                argv = [npx, "-y", package, *extra]
        elif kind == "ps1":
            url = str(spec.get("url") or "")
            if os.name != "nt" or not url:
                slot["error"] = "这个安装命令只支持 Windows PowerShell"
                return False
            fd, tmp = tempfile.mkstemp(prefix="mb-conn-", suffix=".ps1")
            os.close(fd)
            try:
                with urllib.request.urlopen(url, timeout=60) as resp:  # noqa: S310
                    blob = resp.read()
                # 官方脚本多半是 UTF-8 无 BOM；Windows PowerShell 5.1 遇到无 BOM 的
                # .ps1 会按本机 ANSI 解码，脚本里的中文注释/文案直接变乱码、语法解析失败、
                # 退出码 1。落盘前补 BOM，让它按 UTF-8 读。
                if not blob.startswith(b"\xef\xbb\xbf"):
                    try:
                        blob.decode("utf-8")
                        blob = b"\xef\xbb\xbf" + blob
                    except UnicodeDecodeError:
                        pass
                with open(tmp, "wb") as fh:
                    fh.write(blob)
            except OSError as exc:
                slot["error"] = f"下载安装脚本失败：{exc}"
                return False
            argv = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", tmp,
                    *[str(a) for a in (spec.get("args") or [])]]
        else:
            slot["error"] = "这条连接器没声明安装方式"
            return False

        # 有的官方脚本会自己挑安装目录（即梦会挑 PATH 上已有的那份的位置，往往在第三方目录里），
        # 清单可以点名要它装到哪，这里透传过去。
        env = dict(os.environ)
        for key, value in (spec.get("env") or {}).items():
            env[str(key)] = os.path.expandvars(str(value))
        try:
            proc = subprocess.Popen(  # noqa: S603 - 命令来自清单，不是用户输入拼出来的
                argv,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                cwd=str(Path.home()),
                env=env,
                **_no_window(),
            )
            assert proc.stdout is not None
            for line in proc.stdout:
                slot.setdefault("lines", []).append(line.rstrip())
                del slot["lines"][:-40]
            code = proc.wait(timeout=600)
        except (OSError, subprocess.SubprocessError) as exc:
            slot["error"] = f"安装命令没跑起来：{exc}"
            return False
        finally:
            if tmp:
                Path(tmp).unlink(missing_ok=True)
        if code != 0:
            slot["error"] = f"安装命令退出码 {code}"
            return False
        return True

    def _adopt_bin_dir(self, manifest: Mapping[str, Any]) -> None:
        """装完的新目录不在当前进程的 PATH 里（第三方只改用户 PATH）：把它接上。"""
        cmd = str((self._runtime(manifest) or {}).get("cmd") or "")
        if not cmd or shutil.which(cmd):
            return
        for raw in ("%APPDATA%\\npm", "%LOCALAPPDATA%\\douyin-open-cli\\bin",
                    "%USERPROFILE%\\.local\\bin", "%LOCALAPPDATA%\\Microsoft\\WindowsApps"):
            folder = Path(os.path.expandvars(raw))
            if not folder.is_dir():
                continue
            names = [cmd + ext for ext in (".exe", ".cmd", ".bat")] if os.name == "nt" else [cmd]
            if any((folder / name).exists() for name in names):
                os.environ["PATH"] = str(folder) + os.pathsep + os.environ.get("PATH", "")
                return

    def connect_start(self, cid: str) -> dict[str, Any]:
        """点「连接」：落包 → 缺程序就装 → 跑它自己的登录，全程后台走。"""
        handle = _conn_id(cid)
        if not any(r["id"] == handle for r in self.catalog()["connectors"]):
            raise KeyError(f"没有装这个连接器：{handle}")
        self.login_cancel(handle)
        self._opened_url.pop(handle, None)  # 每次点连接都重新算，不拿上次的链接当已开过
        slot: dict[str, Any] = {"stage": "start", "lines": [], "error": "", "url": "", "qr": "", "at": _now()}
        self._connect[handle] = slot
        threading.Thread(
            target=self._connect_run, args=(handle,), daemon=True, name=f"conn-connect-{handle}"
        ).start()
        self._audit(handle, "connect", "started")
        return {"ok": True, "id": handle, "stage": "start"}

    def _connect_run(self, cid: str) -> None:
        slot = self._connect.get(cid) or {}
        if not slot:
            return
        try:
            row = next((r for r in self.catalog()["connectors"] if r["id"] == cid), None)
            if row is None:
                slot["stage"] = "failed"
                slot["error"] = "清单里没有这条连接器"
                return
            if not row.get("installed") or row.get("update"):
                slot["stage"] = "pack"
                self.install(cid)
                self._audit(cid, "connect.pack", "ok")
            manifest = self.manifest(cid)
            if manifest is None:
                slot["stage"] = "failed"
                slot["error"] = "包没落下来"
                return
            if self._program_missing(manifest):
                cmd = str((self._runtime(manifest) or {}).get("cmd") or "")
                if not self._install_spec(manifest):
                    slot["stage"] = "need_program"
                    slot["error"] = f"本机没有 {cmd}，这条没给安装命令，得在它自己的页面装一次"
                    self._audit(cid, "connect", "need_program")
                    return
                slot["stage"] = "install"
                self._audit(cid, "install.cli", "started")
                ok = self._run_install(manifest, slot)
                self.invalidate(cid)
                if ok and self._program_missing(manifest):
                    self._adopt_bin_dir(manifest)
                    self.invalidate(cid)
                if not ok or self._program_missing(manifest):
                    slot["stage"] = "failed"
                    slot["error"] = slot.get("error") or f"装 {cmd} 之后还是找不到它"
                    self._audit(cid, "install.cli", "failed")
                    return
                self.invalidate(cid)
                self._audit(cid, "install.cli", "ok")
            auth = manifest.get("auth") or {}
            slot["stage"] = "checking"
            if str(auth.get("type") or "") == "key":
                slot["stage"] = "ready" if self.status(cid) == "ready" else "need_key"
                if slot["stage"] == "ready":
                    self._fire_ready(cid)
                return
            # CLI 自己报「还没配置应用」（如 lark-cli）→ 先跑它声明的初始化，链接照旧弹给人点
            body = self._status_json(cid, manifest)
            if self._needs_setup(body) and self._step_argv(manifest, "setup"):
                res = self._start_step(cid, manifest, "setup")
                slot.update(stage="setup", step="setup", error="", url=res.get("url") or "",
                            qr=res.get("qr") or "", tail=res.get("tail") or "")
                return
            # 本机已经有授权（比如在豆包里登过，凭据是同一份）就直接接上，别再 init 一遍
            if self.cli_logged_in(cid, manifest):
                slot["stage"] = "ready"
                self._audit(cid, "connect", "already")
                self._fire_ready(cid)
                return
            if self._step_argv(manifest, "login"):
                res = self._start_step(cid, manifest, "login")
                slot.update(stage="login", step="login", url=res.get("url") or "",
                            qr=res.get("qr") or "", tail=res.get("tail") or "")
                return
            # 没声明登录命令：只能问它自己登没登
            slot["stage"] = "ready" if self.check(cid).get("status") == "ready" else "manual"
            if slot["stage"] == "ready":
                self._fire_ready(cid)
        except Exception as exc:  # noqa: BLE001 - 整条链失败要如实回给界面
            slot["stage"] = "failed"
            slot["error"] = str(exc)

    def _fire_ready(self, cid: str) -> None:
        """「这条连上了」之后宿主想做的事。

        只在这一刻叫一次：装包、装程序、初始化、授权都走完了，
        再往下就是业务侧接管（比如飞书连上即接管对话入口、往手机推选 Bot 卡片）。
        """
        hook = self.on_ready
        if hook is None:
            return
        try:
            hook(cid)
        except Exception:  # noqa: BLE001 - 钩子炸了不能把连接流程一起带走
            logger.warning("连上之后的钩子出错：%s", cid, exc_info=True)

    def _connect_payload(self, handle: str, slot: dict[str, Any]) -> dict[str, Any]:
        qr = str(slot.get("qr") or "")
        # 二维码本来是个本机文件路径，界面上没法直接显示。
        # 转成 data URL 交给前端画出来，人拿手机扫就是了，不用去找文件。
        qr_image = ""
        if qr and not qr.startswith("data:"):
            try:
                blob = Path(qr).read_bytes()
                if blob[:4] == b"\x89PNG":
                    qr_image = "data:image/png;base64," + base64.b64encode(blob).decode("ascii")
            except OSError:
                qr_image = ""
        return {
            "ok": True,
            "id": handle,
            "stage": str(slot.get("stage") or ""),
            "status": self.status(handle),
            "url": str(slot.get("url") or ""),
            "qr": qr_image or (qr if qr.startswith("data:") else ""),
            "qrPath": "" if qr_image else qr,
            "error": str(slot.get("error") or ""),
            "tail": "\n".join((slot.get("lines") or [])[-6:]) or str(slot.get("tail") or ""),
        }

    def connect_poll(self, cid: str) -> dict[str, Any]:
        handle = _conn_id(cid)
        slot = self._connect.get(handle)
        if slot is None:
            return {"ok": True, "id": handle, "stage": "", "status": self.status(handle)}
        stage = str(slot.get("stage") or "")
        if stage in ("setup", "login"):
            res = self.login_poll(handle)
            for key in ("url", "qr", "tail"):
                if res.get(key):
                    slot[key] = res[key]
            self._mark_opened(handle, str(res.get("url") or ""))
            if res.get("status") == "connecting":
                return self._connect_payload(handle, slot)
            if res.get("status") == "ready":
                slot["stage"] = "ready"
                slot["error"] = ""
                self._fire_ready(handle)
                return self._connect_payload(handle, slot)
            tail = str(res.get("tail") or "")
            manifest = self.manifest(handle)
            if stage == "setup":
                body = self._status_json(handle, manifest)
                if self._needs_setup(body):
                    # 初始化没成：把 CLI 自己给的原因摆出来，别再让人对着「再点一次」猜
                    slot["stage"] = "failed"
                    slot["error"] = self._cli_reason(body, tail) or "应用初始化没完成，再点一次「连接」"
                    self._audit(handle, "connect.setup", "failed")
                    return self._connect_payload(handle, slot)
                # 初始化成了：一般停在这里，让用户再点一次连接去授权。
                # 飞书例外——它初始化完紧接着就是授权（扫码/链接），
                # 一次「连接」就该把两件事走完，不该让人再点第二下。
                self._audit(handle, "connect.setup", "ok")
                if _is_lark_conn(handle):
                    slot["stage"] = "checking"
                    slot["error"] = ""
                    threading.Thread(
                        target=self._connect_run, args=(handle,), daemon=True,
                        name=f"conn-connect-{handle}-chain",
                    ).start()
                    return self._connect_payload(handle, slot)
                slot["stage"] = "need_again"
                slot["error"] = "应用已就绪，再点一次「连接」完成授权"
                return self._connect_payload(handle, slot)
            slot["stage"] = "failed"
            slot["error"] = self._cli_reason(None, tail) or "登录没完成：再点一次「连接」"
            self._audit(handle, "connect.login", "failed")
        elif stage == "install":
            slot["stage"] = "install"
        return self._connect_payload(handle, slot)

    def connect_cancel(self, cid: str) -> dict[str, Any]:
        handle = _conn_id(cid)
        self.login_cancel(handle)
        slot = self._connect.get(handle)
        if slot is not None and slot.get("stage") in ("start", "install", "login", "setup"):
            slot["stage"] = "cancelled"
        return {"ok": True, "id": handle, "status": self.status(handle)}

    def check(self, cid: str) -> dict[str, Any]:
        """只问一次它自己的 status，结果写进缓存。这不是连通性探测。"""
        handle = _conn_id(cid)
        if self.manifest(handle) is None:
            raise KeyError(f"没有装这个连接器：{handle}")
        self.invalidate(handle)
        return {"ok": True, "id": handle, "status": self.status(handle)}

    # ------------------------------------------------------------ 注入

    def env(self, cid: str) -> dict[str, str]:
        """这条连接该交给 worker 的东西：PATH、Key 变量、MCP 配置位置、SKILL 路径。"""
        handle = _conn_id(cid)
        out: dict[str, str] = {}
        manifest = self.manifest(handle)
        if manifest is None:
            return out
        shim = self.shim_path(handle)
        if shim:
            out["PATH"] = shim + (os.pathsep + os.environ.get("PATH", "") if os.environ.get("PATH") else "")
        kind = str(manifest.get("kind") or "")
        if kind == "mcp":
            self.mcp_servers()  # 顺手刷新 mcp.json
            out["MULTIBOT_MCP_CONFIG"] = str(self.mcp_path)
            out["MULTIBOT_MCP_SERVER"] = handle
        stored = self.secrets(handle)
        for key, value in stored.items():
            if key and value:
                out[key] = str(value)
        skill = self.skill_path(handle)
        if skill is not None:
            out["MULTIBOT_CONN_SKILL"] = str(skill)
        return out

    def all_env(self) -> dict[str, str]:
        """所有已就绪连接的注入值合在一起，给 worker 起进程时用。"""
        out: dict[str, str] = {}
        paths: list[str] = []
        for row in self.catalog()["connectors"]:
            if not row.get("installed") or not self.usable(str(row.get("status") or "")):
                continue
            env = self.env(str(row["id"]))
            for key, value in env.items():
                if key == "PATH":
                    if value:
                        paths.append(value.split(os.pathsep)[0])
                elif key not in ("MULTIBOT_CONN_SKILL", "MULTIBOT_MCP_CONFIG", "MULTIBOT_MCP_SERVER"):
                    out[key] = value
        if paths:
            base = os.environ.get("PATH", "")
            out["PATH"] = os.pathsep.join(dict.fromkeys(paths + ([base] if base else [])))
        if self.mcp_path.is_file():
            out["MULTIBOT_MCP_CONFIG"] = str(self.mcp_path)
        return out

    def mcp_servers(self) -> dict[str, Any]:
        """把 mcp 型连接拼成一份 mcpServers 配置：占位符换成真 Key，写盘供 worker 读。"""
        servers: dict[str, Any] = {}
        for row in self.catalog()["connectors"]:
            cid = str(row.get("id") or "")
            manifest = self.manifest(cid)
            if manifest is None or str(manifest.get("kind") or "") != "mcp":
                continue
            entry = manifest.get("entry") or {}
            url = str(entry.get("url") or "")
            if not url:
                continue
            stored = self.secrets(cid)
            headers = {
                str(k): _fill_vars(str(v), stored) for k, v in (entry.get("headers") or {}).items()
            }
            if any("${" in value for value in headers.values()):
                continue  # Key 还没填，就别往配置里塞半张
            servers[cid] = {"type": "http", "url": _fill_vars(url, stored), "headers": headers}
        blob = {"mcpServers": servers}
        tmp = self.mcp_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(blob, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.mcp_path)
        return blob

    # ------------------------------------------------------------ 审计

    def _audit(self, cid: str, action: str, code: str = "") -> None:
        row = {"ts": _now(), "connector": cid, "action": action, "code": code}
        try:
            with self.audit_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def audit(self, cid: str = "", limit: int = 50) -> list[dict[str, Any]]:
        if not self.audit_path.is_file():
            return []
        rows: list[dict[str, Any]] = []
        for line in self.audit_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if cid and str(row.get("connector") or "") != _conn_id(cid):
                continue
            rows.append(row)
        return rows[-max(1, int(limit)):]

    # ------------------------------------------------------------ 授权矩阵

    def grants(self) -> dict[str, Any]:
        if not self.grants_path.is_file():
            return {}
        try:
            data = json.loads(self.grants_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {}
        return data if isinstance(data, dict) else {}

    def set_grant(self, cid: str, actor: str) -> dict[str, Any]:
        """给某个 Bot / 组开某条连接。动作不再存在，这里只记「谁能用这条线」。"""
        handle = _conn_id(cid)
        if self.manifest(handle) is None:
            raise KeyError(f"没有装这个连接器：{handle}")
        data = self.grants()
        data.setdefault(handle, {})[str(actor)] = True
        tmp = self.grants_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.grants_path)
        return {"ok": True, "id": handle, "actor": str(actor)}


# ------------------------------------------------------------------ 工具


def local_name(local: Mapping[str, Any] | None) -> str:
    return str((local or {}).get("name") or "")


def _inside(root: Path, rel: str) -> bool:
    if not rel or os.path.isabs(rel) or rel.startswith(("/", "\\")):
        return False
    target = (root / rel).resolve()
    try:
        target.relative_to(root.resolve())
    except ValueError:
        return False
    return True


def _find_package_root(unpack: Path) -> Path | None:
    if (unpack / "connector.json").is_file():
        return unpack
    for item in unpack.iterdir():
        if item.is_dir() and (item / "connector.json").is_file():
            return item
    return None


def _sha256_file_from_dir(path: Path) -> str:
    h = hashlib.sha256()
    for item in sorted(p for p in path.rglob("*") if p.is_file()):
        rel = item.relative_to(path).as_posix()
        h.update(rel.encode("utf-8"))
        h.update(b"\0")
        h.update(_sha256_file(item).encode("ascii"))
    return h.hexdigest()


_VAR_RE = re.compile(r"\$\{([A-Za-z0-9_]+)\}")


def _fill_vars(template: str, values: Mapping[str, Any]) -> str:
    """把 ${VAR} 换成真值；缺值就原样留着，调用方据此判断「还差哪一项」。"""
    return _VAR_RE.sub(lambda m: str(values.get(m.group(1)) or m.group(0)), template)


def _find_url(lines: Iterable[str]) -> str:
    for line in lines:
        hit = _URL_RE.search(str(line))
        if hit:
            return hit.group(0)
    return ""


def _find_device_code(lines: Iterable[str]) -> str:
    for line in lines:
        hit = _DEVICE_CODE_RE.search(str(line))
        if hit:
            return hit.group(1)
    return ""


def _find_qr(lines: Iterable[str]) -> str:
    for line in lines:
        hit = _QR_RE.search(str(line))
        if hit:
            return hit.group(1).strip()
    return ""


def open_url(url: str) -> bool:
    """让系统按默认浏览器打开链接。壳里的 window.open 不一定被放行，这条是确定的。"""
    if not url.lower().startswith(("http://", "https://", "mailto:")):
        return False
    try:
        if os.name == "nt":
            os.startfile(url)  # noqa: S606 - 链接来自 CLI 输出或页面点击，且已限定协议
        else:
            subprocess.Popen(  # noqa: S603,S607 - 只开链接，不带其它参数
                ["open" if sys.platform == "darwin" else "xdg-open", url],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
            )
        return True
    except OSError:
        return False


# ------------------------------------------------------------------ 路由

def attach_connector_routes(app: Any, *, store: ConnectorStore) -> None:
    from fastapi.responses import JSONResponse

    def _bad(exc: Exception, status: int = 400) -> Any:
        return JSONResponse(status_code=status, content={"ok": False, "reason": str(exc)})

    @app.get("/ai/connectors", name="conn.list")
    def conn_list() -> dict[str, Any]:
        return {"ok": True, **store.catalog()}

    @app.get("/ai/connectors/audit", name="conn.audit")
    def conn_audit(id: str = "", limit: int = 50) -> dict[str, Any]:
        return {"ok": True, "rows": store.audit(id, limit)}

    @app.get("/ai/connectors/env", name="conn.env")
    def conn_env(id: str = "") -> dict[str, Any]:
        """这条连接交给 worker 的东西；不传 id 就是全部已就绪的合在一起。"""
        if not id:
            return {"ok": True, "env": store.all_env(), "mcp": store.mcp_servers()}
        return {"ok": True, "id": id, "env": store.env(id), "skill": store.skill_text(id)}

    @app.post("/ai/connectors/install", name="conn.install")
    def conn_install(payload: dict[str, Any]) -> Any:
        cid = str(payload.get("id") or "")
        try:
            manifest = store.install(cid)
        except (ValueError, OSError, KeyError) as exc:
            return _bad(exc)
        return {"ok": True, "id": cid, "version": str(manifest.get("version") or ""),
                "status": store.status(cid)}

    @app.post("/ai/connectors/remove", name="conn.remove")
    def conn_remove(payload: dict[str, Any]) -> Any:
        try:
            return {"ok": True, **store.remove(str(payload.get("id") or ""))}
        except (ValueError, KeyError) as exc:
            return _bad(exc, 404)

    @app.post("/ai/connectors/auth", name="conn.auth")
    def conn_auth(payload: dict[str, Any]) -> Any:
        """key 型填凭证。cli 型不从这里过：它走 /auth/start 跑自己的登录命令。"""
        cid = str(payload.get("id") or "")
        try:
            if payload.get("ready"):
                return _bad(ValueError("没有「点一下就算授权」：cli 型跑它自己的登录命令，key 型存 Key 后由本机事实判状态"))
            if payload.get("clear"):
                return {"ok": True, **store.auth_clear(cid)}
            return {"ok": True, **store.auth_key(cid, payload.get("fields") or {},
                                                  label=str(payload.get("label") or ""))}
        except (ValueError, KeyError) as exc:
            return _bad(exc)

    @app.post("/ai/connectors/connect", name="conn.connect")
    def conn_connect(payload: dict[str, Any]) -> Any:
        """界面上唯一那个按钮：缺程序就先装程序，再跑它自己的登录。"""
        try:
            return store.connect_start(str(payload.get("id") or ""))
        except (ValueError, KeyError) as exc:
            return _bad(exc, 404)

    @app.get("/ai/connectors/connect/poll", name="conn.connect.poll")
    def conn_connect_poll(id: str = "") -> Any:
        return store.connect_poll(id)

    @app.post("/ai/connectors/connect/cancel", name="conn.connect.cancel")
    def conn_connect_cancel(payload: dict[str, Any]) -> Any:
        try:
            return store.connect_cancel(str(payload.get("id") or ""))
        except (ValueError, KeyError) as exc:
            return _bad(exc, 404)

    @app.post("/ai/connectors/auth/start", name="conn.auth.start")
    def conn_auth_start(payload: dict[str, Any]) -> Any:
        try:
            return store.login_start(str(payload.get("id") or ""))
        except (ValueError, KeyError) as exc:
            return _bad(exc)

    @app.get("/ai/connectors/auth/poll", name="conn.auth.poll")
    def conn_auth_poll(id: str = "") -> Any:
        return store.login_poll(id)

    @app.post("/ai/connectors/auth/cancel", name="conn.auth.cancel")
    def conn_auth_cancel(payload: dict[str, Any]) -> Any:
        cid = str(payload.get("id") or "")
        store.login_cancel(cid)
        try:
            return {"ok": True, **store.check(cid)}
        except KeyError as exc:
            return _bad(exc, 404)

    @app.get("/ai/connectors/check", name="conn.check")
    def conn_check(id: str = "") -> Any:
        try:
            return store.check(id)
        except (ValueError, KeyError) as exc:
            return _bad(exc, 404)

    @app.post("/ai/connectors/grant", name="conn.grant")
    def conn_grant(payload: dict[str, Any]) -> Any:
        try:
            return {"ok": True, **store.set_grant(
                str(payload.get("id") or ""),
                str(payload.get("actor") or ""),
            )}
        except (ValueError, KeyError) as exc:
            return _bad(exc)


__all__ = [
    "ConnectorStore",
    "STATUSES",
    "attach_connector_routes",
]
