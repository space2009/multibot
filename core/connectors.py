# -*- coding: utf-8 -*-
"""连接器：把外部程序接成一条能跑的命令。

分层只有三层，互相不串味：

    packages/conn-v1-<sha256>/   装好的包（connector.json + bin/ + skill/）
    state/connectors.json        装了什么、哪个账号就绪了、shim 对应谁
    vault/accounts.json          凭证（Windows 走 DPAPI 封，其它平台退 base64 并标明）

两条铁律：

1. **包里不放凭证。** ``connector.json`` 只允许声明凭证字段（key/label/secret），
   值一律进 vault；包里出现 token 就等于泄露面扩大一圈。
2. **错误码只有六个。** 上游千奇百怪，编导只认
   ``AUTH_NOT_READY / AUTH_EXPIRED / PERM_DENIED / RATE_LIMIT / QUOTA / UPSTREAM``。

清单是一张官方托管的 JSON（``DEFAULT_CATALOG``），读不到就退项目内
``connectors/catalog.json``；两项都没有就回空表 + 原因，本地已装的照旧列出。

清单项两种形态，装完都是 ``conn-v1-<sha256>``：

    {"id":"ark","url":"conn-ark-0.1.0.zip","sha256":"…"}   远端包
    {"id":"jimeng","manifest":{…connector.json…}}            内联清单（P0 内置项）

跑法（不用起服务）：
    py -3.12 -c "from core.connectors import ConnectorStore; …"
"""

from __future__ import annotations

import base64
import hashlib
import http.server
import json
import os
import queue
import secrets
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping

from core.remote import read_text as _read_remote

DEFAULT_CATALOG = "https://raw.githubusercontent.com/space2009/multibot/main/connectors/catalog.json"

# 归一错误码：只有这六个，编导按码降级，不看引擎品牌。
ERROR_CODES = (
    "AUTH_NOT_READY",
    "AUTH_EXPIRED",
    "PERM_DENIED",
    "RATE_LIMIT",
    "QUOTA",
    "UPSTREAM",
)

# 包内只许这三样，多一个文件整包拒（与小组预设「只认 preset.json」同一口径）。
ALLOWED_TOP = ("connector.json", "bin", "skill")

KINDS = ("cli", "mcp", "http", "stream")
AUTH_TYPES = ("none", "apikey", "oauth2", "device_code", "app_cred", "cli")

# 引擎真能走完的授权形态。device_code 没有真实的轮询实现，不许登记成它——
# 登记了就直接判 unsupported，页面照实说「这个授权方式还没做」，不再假装待授权。
_SUPPORTED_AUTH = ("none", "apikey", "oauth2", "app_cred", "cli")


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
    # 96 是给包指纹留的：conn-v1- + 64 位 hex = 72，截到 64 就会指向不存在的目录。
    keep = [ch for ch in str(text or "") if ch.isalnum() or ch in "-_."]
    return "".join(keep)[:96]


def _conn_id(text: str) -> str:
    """外部传进来的连接器 id：必须是一段安全目录名。"""
    raw = str(text or "").strip()
    cid = _safe_id(raw)
    # 清洗后跟原文不一致，说明本来就带了非法字符（"/abs"、"a b"），不能猜着改名，直接拒。
    if not cid or cid != raw or cid.startswith(".") or ".." in cid:
        raise ValueError(f"连接器 id 不合法：{text!r}")
    return cid


# ------------------------------------------------------------------ 凭证封装


def _seal(text: str) -> dict[str, str]:
    """封一段凭证。Windows 用 DPAPI（跟着当前用户走），其它平台退 base64 并标明。"""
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


# ------------------------------------------------------------------ 回环


class _Loopback:
    """本机回环监听：只为接一次 OAuth 回调。

    钉钉/飞书这类要求回调地址跟开发者后台登记的一模一样，所以端口是固定的，
    不能随机——端口一变，用户那边登记的对不上，回调就永远回不来。
    """

    def __init__(self, *, port: int, path: str) -> None:
        self.port = int(port)
        self.path = str(path or "/cb")
        self.hits: queue.Queue = queue.Queue()
        self._httpd: Any = None

    def start(self) -> None:
        box = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 - 基类要求这个名字
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path != box.path:
                    self.send_response(404)
                    self.end_headers()
                    return
                query = urllib.parse.parse_qs(parsed.query)
                box.hits.put({k: (v[0] if v else "") for k, v in query.items()})
                body = (
                    "<!doctype html><meta charset='utf-8'>"
                    "<body style='font-family:-apple-system,sans-serif;padding:48px;color:#222'>"
                    "<h3>授权已完成</h3><p>可以回到 MultiBot 了，这个页面能关掉。</p></body>"
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args: Any) -> None:  # noqa: D401 - 不打日志
                return

        self._httpd = http.server.ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        self._httpd.daemon_threads = True
        threading.Thread(target=self._httpd.serve_forever, daemon=True, name=f"oauth-cb-{self.port}").start()

    def wait(self, timeout: float = 300.0) -> dict[str, Any] | None:
        try:
            return self.hits.get(timeout=float(timeout))
        except queue.Empty:
            return None

    def stop(self) -> None:
        httpd, self._httpd = self._httpd, None
        if httpd is None:
            return
        try:
            httpd.shutdown()
        except Exception:  # noqa: BLE001 - 已经停了就算了
            pass
        try:
            httpd.server_close()
        except Exception:  # noqa: BLE001
            pass


# ------------------------------------------------------------------ 主体


class ConnectorStore:
    """连接器的安装、授权、调用、审计。宿主不关心连的是谁。"""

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
        vault = base / "vault"
        vault.mkdir(parents=True, exist_ok=True)
        self.vault_path = vault / "accounts.json"
        self.project_root = Path(project_root) if project_root else None
        self.catalog_url = catalog_url or DEFAULT_CATALOG
        # oauth2 授权流程活在内存里：进程一退，监听和 state 一起消失，不留半截。
        self._oauth: dict[str, dict[str, Any]] = {}

    # ------------------------------------------------------------ 状态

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
        """取某个连接器当前账号的凭证明文；只在进程内用，不往外发。"""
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
        """读连接器自述；id 对不上就算没装好。"""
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

    # ------------------------------------------------------------ 清单

    def _read_catalog(self) -> tuple[list[dict[str, Any]], str]:
        """远端优先，读不到退项目内清单；两份都不行就回空表 + 原因。"""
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
        # 官方下架了、本地还装着的：必须列出来，否则卸不掉。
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
        # 没装时也把内联清单当成「将要装的样子」来渲染，否则列表里看不到授权方式和动作。
        manifest = self.manifest(cid) or {}
        if not manifest and isinstance(entry.get("manifest"), dict):
            manifest = dict(entry["manifest"])
        version = str(entry.get("version") or manifest.get("version") or "0.0.0")
        installed_version = str((local or {}).get("version") or "")
        account = (self._state()["accounts"].get(cid) or {})
        manifest_actions = [
            {
                "id": str((a or {}).get("id") or ""),
                "title": str((a or {}).get("title") or ""),
                "readonly": bool((a or {}).get("readonly")),
            }
            for a in (manifest.get("actions") or [])
        ]
        auth_fields = [
            {"key": str((f or {}).get("key") or ""), "label": str((f or {}).get("label") or "")}
            for f in ((manifest.get("auth") or {}).get("fields") or [])
        ]
        package_key = str(((local or {}) and self._state()["installed"].get(cid) or {}).get("packageKey") or "")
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
            "authType": str((manifest.get("auth") or {}).get("type") or "none"),
            "authFields": auth_fields,
            "accountLabel": str(account.get("label") or ""),
            "actions": [str((a or {}).get("id") or "") for a in (manifest.get("actions") or [])],
            "actionRows": manifest_actions,
            "packageKey": package_key,
            "runtime": self._runtime(manifest),
            "evidence": self._evidence(account),
            "usable": self.usable(state),
            "orphan": orphan,
        }

    # ------------------------------------------------------------ 状态机

    def _runtime(self, manifest: Mapping[str, Any]) -> dict[str, Any]:
        """cli 型连接器到底能不能落地跑：命令在不在本机。

        device_code 那种授权是主人自己点的「已授权」，系统没验过任何东西；
        声明归声明，程序不在就是不在，状态里得说实话。
        """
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

    def status(self, cid: str) -> str:
        """not_installed / cli_missing / unsupported / installed / connecting / configured / ready / expired。

        **ready 只由证据产生**：凭证在 + 有过一次成功的调用 + 没过期。
        没有任何一条路径能靠「人点一下」把它置成 ready——那是上一版的病根。
        """
        handle = _conn_id(cid)
        manifest = self.manifest(handle)
        if manifest is None:
            return "not_installed"
        if not self._runtime(manifest).get("found", True):
            return "cli_missing"
        auth = manifest.get("auth") or {}
        auth_type = str(auth.get("type") or "none")
        if auth_type not in _SUPPORTED_AUTH:
            return "unsupported"

        account = self._state()["accounts"].get(handle) or {}
        if account.get("expiredAt"):
            return "expired"
        if (self._oauth.get(handle) or {}).get("status") == "waiting":
            return "connecting"  # 只有「还在等回调」才算连接中，拿到凭证就按证据算
        if auth_type == "none":
            return "ready"  # 没有凭证可撒谎
        if not self._has_credential(handle, manifest):
            return "installed"
        if account.get("pending"):
            return "installed"
        if self._evidence(account):
            return "ready"
        return "configured"

    def _has_credential(self, cid: str, manifest: Mapping[str, Any]) -> bool:
        """凭证到位了没：apikey 看 vault 里那些字段，oauth2 看 token，cli 看有没有验过一次。"""
        auth = manifest.get("auth") or {}
        auth_type = str(auth.get("type") or "none")
        if auth_type == "cli":
            return True  # 登录在 CLI 自己那边，本系统只认 verify 结果
        stored = self.secrets(cid)
        if auth_type == "oauth2":
            return bool(stored.get("access_token"))
        declared = [str((f or {}).get("key") or "") for f in (auth.get("fields") or [])]
        return bool(declared) and all(stored.get(k) for k in declared)

    @staticmethod
    def _evidence(account: Mapping[str, Any]) -> dict[str, Any]:
        row = account.get("evidence") if isinstance(account.get("evidence"), dict) else {}
        return dict(row or {}) if row.get("at") else {}

    def _mark_evidence(self, cid: str, action: str) -> None:
        data = self._state()
        account = data["accounts"].setdefault(_conn_id(cid), {})
        account["evidence"] = {"at": _now(), "action": str(action)}
        account.pop("expiredAt", None)
        self._save(data)

    @staticmethod
    def usable(status: str) -> bool:
        """能不能真调。configured 是「有凭证但还没成功调过」，照样能调，第一次成功就升 ready。"""
        return status in ("ready", "configured")

    # ------------------------------------------------------------ 安装

    def _entry(self, cid: str) -> dict[str, Any] | None:
        for row in self.catalog()["connectors"]:
            if row["id"] == _conn_id(cid) and not row.get("orphan"):
                return row
        return None

    def install(self, cid: str) -> dict[str, Any]:
        """校验 → 解到 staging → 换上去 → 写 shim。失败不动现有目录。"""
        handle = _conn_id(cid)
        # 清单行里没有 manifest 正文，得回原始 entry 找。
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
            key = "conn-v1-" + _sha256_file_from_dir(payload)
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
            # 换了包：旧包留着没用，删掉（同 key 时等于没动）。
            old = str(previous.get("packageKey") or "")
            if old and old != key:
                shutil.rmtree(self.pkg_root / _safe_id(old), ignore_errors=True)
            return self.manifest(handle) or {}
        finally:
            shutil.rmtree(staging, ignore_errors=True)
            archive.unlink(missing_ok=True)

    def _materialize(self, entry: Mapping[str, Any], staging: Path, archive: Path) -> Path:
        """把清单项落成一份包目录：内联清单直接写；远端包下载 + 校验 + 解开。"""
        inline = entry.get("manifest")
        if isinstance(inline, dict):
            payload = staging / "unpack"
            payload.mkdir(parents=True, exist_ok=True)
            (payload / "connector.json").write_text(
                json.dumps(inline, ensure_ascii=False, indent=2), encoding="utf-8"
            )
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
        auth_type = str((manifest.get("auth") or {}).get("type") or "none")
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
        if kind == "http" and not str(entry.get("baseUrl") or ""):
            raise ValueError("http 型必须写 entry.baseUrl")
        if not isinstance(manifest.get("actions"), list) or not manifest["actions"]:
            raise ValueError("至少要声明一个 action")
        return manifest

    def remove(self, cid: str) -> dict[str, Any]:
        handle = _conn_id(cid)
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
        runtime = manifest.get("runtime") or {}
        needs = str(runtime.get("requires") or "none")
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
            "requires": needs,
        }
        self._save(data)
        return name

    def shim_path(self, cid: str) -> str:
        row = self._state()["shims"].get(_conn_id(cid)) or {}
        return str(row.get("path") or "")

    # ------------------------------------------------------------ 授权
    #
    # 三条形态，各走各的真路，没有「人点一下就算授权」这回事：
    #   apikey / app_cred：把 Key 存进 vault → configured；
    #                     第一次真调成功 → 记证据 → ready。
    #   oauth2：拉浏览器 → 本机回环收 code → 换 token 存 vault →
    #           清单声明了 verifyAction 就立刻验一次 → ready。
    #   cli：登录在人家 CLI 里做，本系统只跑一次 verifyAction 证明登着。

    def auth_submit(
        self,
        cid: str,
        fields: Mapping[str, Any] | None = None,
        *,
        label: str = "",
    ) -> dict[str, Any]:
        """写入 Key 类凭证。写完只是 configured——能不能用，得真调一次才算。"""
        handle = _conn_id(cid)
        manifest = self.manifest(handle)
        if manifest is None:
            raise KeyError(f"没有装这个连接器：{handle}")
        auth = manifest.get("auth") or {}
        auth_type = str(auth.get("type") or "none")
        if auth_type not in ("apikey", "app_cred", "oauth2"):
            raise ValueError(f"「{handle}」的授权方式是 {auth_type}，不走表单"
                             + ("：去它的客户端登录，回来点「验证」" if auth_type == "cli" else ""))

        declared = [str((f or {}).get("key") or "") for f in (auth.get("fields") or [])]
        given = {k: str(v) for k, v in (fields or {}).items() if str(v).strip()}
        missing = [k for k in declared if k not in given]
        if missing:
            raise ValueError(f"缺少凭证字段：{', '.join(missing)}")
        vault = self._vault()
        vault[handle] = _seal(json.dumps(given, ensure_ascii=False))
        self._save_vault(vault)

        data = self._state()
        account = data["accounts"].setdefault(handle, {})
        account.update(
            {
                "pending": False,
                "credentialAt": _now(),
                "label": label or account.get("label") or "",
                "fields": {k: "已保存" for k in declared},
            }
        )
        account.pop("evidence", None)  # 换了 Key，旧证据作废
        self._save(data)
        return {"ok": True, "id": handle, "status": self.status(handle),
                "hint": "Key 已存本机。跑一次动作（或点「验证」）成功之后才算真连上"}

    def auth_clear(self, cid: str) -> dict[str, Any]:
        handle = _conn_id(cid)
        self._oauth_stop(handle)
        data = self._state()
        data["accounts"].pop(handle, None)
        self._save(data)
        vault = self._vault()
        if vault.pop(handle, None) is not None:
            self._save_vault(vault)
        return {"ok": True, "id": handle, "status": self.status(handle)}

    # ------------------------------------------------------ oauth2：真流程

    def _oauth_spec(self, manifest: Mapping[str, Any]) -> dict[str, Any]:
        auth = dict(manifest.get("auth") or {})
        import urllib.parse as _p

        for key in ("authorizeUrl", "tokenUrl", "redirectPort"):
            if not auth.get(key):
                raise ValueError(f"oauth2 清单缺 {key}")
        port = int(auth["redirectPort"])
        redirect = f"http://127.0.0.1:{port}{auth.get('redirectPath') or '/cb'}"
        return {
            "authorizeUrl": str(auth["authorizeUrl"]),
            "tokenUrl": str(auth["tokenUrl"]),
            "scope": str(auth.get("scope") or ""),
            "port": port,
            "redirect": redirect,
            "redirectPath": str(auth.get("redirectPath") or "/cb"),
            "clientIdKey": str(auth.get("clientIdKey") or "client_id"),
            "clientSecretKey": str(auth.get("clientSecretKey") or "client_secret"),
            "extra": dict(auth.get("extraAuthParams") or {}),
            "tokenBody": str(auth.get("tokenBody") or "json"),
            "tokenGrant": str(auth.get("tokenGrant") or "authorization_code"),
            "tokenMap": dict(auth.get("tokenMap") or {}),
            "verifyAction": str(auth.get("verifyAction") or ""),
            # 回调里那个参数的叫法不一样：钉钉叫 authCode，多数是 code
            "codeParam": str(auth.get("codeParam") or "code"),
            "quoted": _p.quote(redirect, safe=""),
        }

    def oauth_start(self, cid: str) -> dict[str, Any]:
        """起本机回环 + 给出授权页地址。返回后由界面去打开浏览器。"""
        handle = _conn_id(cid)
        manifest = self.manifest(handle)
        if manifest is None:
            raise KeyError(f"没有装这个连接器：{handle}")
        if str((manifest.get("auth") or {}).get("type") or "") != "oauth2":
            raise ValueError(f"「{handle}」不是 oauth2 授权，不用走浏览器")
        spec = self._oauth_spec(manifest)
        secret = self.secrets(handle)
        client_id = str(secret.get(spec["clientIdKey"]) or "")
        client_secret = str(secret.get(spec["clientSecretKey"]) or "")
        if not client_id or not client_secret:
            raise ValueError("先在详情里填 Client ID / Client Secret 并保存，再点连接")

        self._oauth_stop(handle)
        state = secrets.token_urlsafe(16)
        slot: dict[str, Any] = {"state": state, "status": "waiting", "code": "", "error": "", "at": _now()}
        server = _Loopback(port=spec["port"], path=spec["redirectPath"])
        try:
            server.start()
        except OSError as exc:
            raise ValueError(f"本机 {spec['port']} 端口占不上（{exc}），先关掉占这个端口的程序") from exc
        slot["server"] = server
        slot["spec"] = spec
        slot["client"] = (client_id, client_secret)
        self._oauth[handle] = slot

        def watch() -> None:
            try:
                hit = server.wait(timeout=float(spec.get("waitSeconds") or 300))
            except Exception:  # noqa: BLE001 - 超时 / 端口出错都算没拿到
                hit = None
            try:
                if not hit:
                    slot.update({"status": "error", "error": "等太久没等到回调（可能是浏览器没点允许本地网络）"})
                    return
                if str(hit.get("state") or "") != state:
                    slot.update({"status": "error", "error": "回调里的 state 对不上，拒收"})
                    return
                if hit.get("error"):
                    slot.update({"status": "error", "error": f"授权被拒：{hit['error']}"})
                    return
                code = str(hit.get(spec["codeParam"]) or hit.get("code") or "")
                tokens = self._oauth_exchange(slot, code)
                slot.update({"status": "done", "code": code})
                self._oauth_save(handle, tokens, spec)
            except Exception as exc:  # noqa: BLE001 - 任何意外都转成人话
                slot.update({"status": "error", "error": str(exc)})
            finally:
                server.stop()

        threading.Thread(target=watch, daemon=True, name=f"oauth-{handle}").start()

        params = {
            "redirect_uri": spec["redirect"],
            "response_type": "code",
            "client_id": client_id,
            "state": state,
        }
        if spec["scope"]:
            params["scope"] = spec["scope"]
        params.update({str(k): str(v) for k, v in spec["extra"].items()})
        url = spec["authorizeUrl"] + ("&" if "?" in spec["authorizeUrl"] else "?") + urllib.parse.urlencode(params)
        return {"ok": True, "id": handle, "status": "connecting", "authorizeUrl": url,
                "redirect": spec["redirect"], "expiresIn": 300}

    def oauth_poll(self, cid: str) -> dict[str, Any]:
        handle = _conn_id(cid)
        slot = self._oauth.get(handle) or {}
        state = str(slot.get("status") or "")
        if not slot:
            return {"ok": True, "id": handle, "status": self.status(handle)}
        if state == "waiting":
            return {"ok": True, "id": handle, "status": "connecting"}
        if state == "error":
            self._oauth.pop(handle, None)
            return {"ok": False, "id": handle, "status": self.status(handle), "error": str(slot.get("error") or "")}
        self._oauth.pop(handle, None)
        return {"ok": True, "id": handle, "status": self.status(handle)}

    def oauth_cancel(self, cid: str) -> dict[str, Any]:
        handle = _conn_id(cid)
        self._oauth_stop(handle)
        return {"ok": True, "id": handle, "status": self.status(handle)}

    def _oauth_stop(self, handle: str) -> None:
        slot = self._oauth.pop(handle, None)
        if not slot:
            return
        server = slot.get("server")
        try:
            server.stop() if server is not None else None
        except Exception:  # noqa: BLE001 - 关监听失败不影响状态
            pass

    def _oauth_exchange(self, slot: Mapping[str, Any], code: str) -> dict[str, Any]:
        import urllib.parse as _p

        if not code:
            raise ValueError("回调里没有 code")
        spec = slot["spec"]
        client_id, client_secret = slot["client"]
        payload = {
            "client_id": client_id,
            "clientId": client_id,
            "client_secret": client_secret,
            "clientSecret": client_secret,
        }
        payload.update(spec["extra"])
        payload["code"] = code
        payload["grant_type"] = spec["tokenGrant"]
        payload["grantType"] = spec["tokenGrant"]
        if spec["tokenBody"] == "form":
            body = _p.urlencode(payload).encode("utf-8")
            headers = {"Content-Type": "application/x-www-form-urlencoded"}
        else:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers = {"Content-Type": "application/json"}
        req = urllib.request.Request(spec["tokenUrl"], data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 - 官方源
                raw = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            blob = exc.read().decode("utf-8", "replace")
            raise ValueError(f"换 token 被拒（HTTP {exc.code}）：{_tail(blob)}") from exc
        data = json.loads(raw)
        mapping = spec["tokenMap"] or {}
        access = str(data.get(mapping.get("access") or "access_token") or "")
        if not access:
            raise ValueError(f"换 token 的回包里没有 access_token：{_tail(raw)}")
        refresh = str(data.get(mapping.get("refresh") or "refresh_token") or "")
        expire = data.get(mapping.get("expire") or "expires_in") or data.get("expireIn") or 0
        return {"access_token": access, "refresh_token": refresh, "expires_in": expire}

    def _oauth_save(self, handle: str, tokens: Mapping[str, Any], spec: Mapping[str, Any]) -> None:
        vault = self._vault()
        base = dict(self.secrets(handle))
        base.update({k: str(v) for k, v in tokens.items() if v})
        vault[handle] = _seal(json.dumps(base, ensure_ascii=False))
        self._save_vault(vault)
        data = self._state()
        account = data["accounts"].setdefault(handle, {})
        account.update({"pending": False, "credentialAt": _now()})
        account.pop("evidence", None)
        self._save(data)
        verify = str(spec.get("verifyAction") or "")
        if verify:
            result = self.call(handle, verify, {})
            if not result.get("ok"):
                err = (result.get("error") or {}).get("message") or ""
                data = self._state()
                data["accounts"].setdefault(handle, {})["lastError"] = str(err)[:300]
                self._save(data)

    # ------------------------------------------------------------ 调用

    def call(self, cid: str, action: str, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """调一个动作。做不成也要回六个归一码里的一个，别抛裸异常给编导。"""
        handle = _conn_id(cid)
        manifest = self.manifest(handle)
        if manifest is None:
            return _fail("UPSTREAM", f"没有装这个连接器：{handle}")
        status = self.status(handle)
        if status == "installed":
            auth = str((manifest.get("auth") or {}).get("type") or "none")
            hint = "先填 Key 并保存" if auth in ("apikey", "app_cred") else "先走一次授权"
            if auth == "cli":
                hint = "先去它的客户端登录，再点「验证」跑一次"
            return _fail("AUTH_NOT_READY", f"连接器「{handle}」还没授权：{hint}")
        if status == "unsupported":
            auth = str((manifest.get("auth") or {}).get("type") or "")
            return _fail("AUTH_NOT_READY", f"「{handle}」声明的授权方式 {auth} 引擎还没实现，换一条通道")
        if status == "cli_missing":
            cmd = str((manifest.get("entry") or {}).get("cmd") or "")
            return _fail(
                "AUTH_NOT_READY",
                f"本机找不到命令「{cmd}」：「{handle}」只是登记了授权，程序没装。装上它，或换方舟/百炼的 Key",
            )
        if status == "expired":
            return _fail("AUTH_EXPIRED", f"连接器「{handle}」的凭证已过期")
        spec = None
        for item in manifest.get("actions") or []:
            if str((item or {}).get("id") or "") == str(action):
                spec = item
                break
        if spec is None:
            raise ValueError(f"这个连接器没有动作：{action}")

        started = time.time()
        kind = str(manifest.get("kind") or "cli")
        try:
            if kind == "cli":
                result = self._call_cli(handle, manifest, spec, args or {})
            elif kind == "http":
                result = self._call_http(handle, manifest, spec, args or {})
            else:
                result = _fail("UPSTREAM", f"P0 还不支持 {kind} 型连接器的调用")
        except (OSError, ValueError) as exc:
            result = _fail("UPSTREAM", str(exc))
        self._audit(
            handle,
            str(action),
            readonly=bool(spec.get("readonly")),
            ms=int((time.time() - started) * 1000),
            code="" if result.get("ok") else str((result.get("error") or {}).get("code") or "UPSTREAM"),
        )
        if result.get("ok"):
            # 证据只由「真调成功」产生。这一行就是 ready 的唯一来源。
            self._mark_evidence(handle, str(action))
        return result

    def _call_cli(
        self,
        cid: str,
        manifest: Mapping[str, Any],
        spec: Mapping[str, Any],
        args: Mapping[str, Any],
    ) -> dict[str, Any]:
        entry = manifest.get("entry") or {}
        cmd = str(entry.get("cmd") or "")
        pkg = self.pkg_dir(cid)
        external = bool(entry.get("external"))
        if external:
            if not shutil.which(cmd):
                return _fail("AUTH_NOT_READY", f"本机找不到命令「{cmd}」：先装它再来调")
            argv0 = cmd
            cwd = str(pkg) if pkg else None
        else:
            if pkg is None:
                return _fail("UPSTREAM", "包目录找不到了，重装一次")
            argv0 = str(pkg / cmd)
            cwd = str(pkg)
        template = spec.get("argv") or []
        argv = [argv0]
        for item in template:
            argv.append(_fill(str(item), args))
        if not template and args:
            for key, value in args.items():
                argv.extend([f"--{key}", str(value)])

        timeout = float(spec.get("timeout") or manifest.get("timeout") or 900)
        env = os.environ.copy()
        if pkg is not None:
            env["PATH"] = str(pkg / "bin") + os.pathsep + self.shim_path(cid) + os.pathsep + env.get("PATH", "")
        proc = subprocess.run(  # noqa: S603 - 命令来自我们自己校验过的包
            argv,
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            encoding="utf-8",
            errors="replace",
        )
        if proc.returncode != 0:
            blob = (proc.stderr or "") + (proc.stdout or "")
            return _fail(_map_error(manifest, proc.returncode, blob), _tail(blob) or f"退出码 {proc.returncode}")
        return {"ok": True, "data": {"stdout": proc.stdout, "code": 0}}

    def _call_http(
        self,
        cid: str,
        manifest: Mapping[str, Any],
        spec: Mapping[str, Any],
        args: Mapping[str, Any],
    ) -> dict[str, Any]:
        entry = manifest.get("entry") or {}
        auth = manifest.get("auth") or {}
        base = str(entry.get("baseUrl") or "").rstrip("/")
        # path 可以带 {task_id} 这类占位：异步任务型接口（百炼）就是「提交 → 拿 id 查」。
        raw_path = str(spec.get("path") or "")
        path = _fill(raw_path, args)
        templated = {k for k in args if "{" + str(k) + "}" in raw_path}
        method = str(spec.get("method") or "POST").upper()
        url = base + path
        headers = {"Content-Type": "application/json"}
        # 动作级请求头：百炼异步必须带 X-DashScope-Async: enable，少了直接报不支持同步调用。
        for key, value in (spec.get("headers") or {}).items():
            headers[str(key)] = _fill(str(value), args)
        secrets = self.secrets(cid)
        if str(auth.get("type") or "none") == "apikey":
            key = secrets.get(str((auth.get("fields") or [{}])[0].get("key") or "api_key"), "")
            if not key:
                return _fail("AUTH_NOT_READY", "没拿到 API Key，重新授权一次")
            header = str(auth.get("header") or "Authorization")
            headers[header] = str(auth.get("prefix") or "Bearer ") + key
        elif str(auth.get("type") or "none") == "oauth2":
            # 扫码换来的 access token 直接进请求头：钉钉用 x-acs-dingtalk-access-token，多数用 Bearer
            token = str(secrets.get("access_token") or "")
            if not token:
                return _fail("AUTH_NOT_READY", "还没拿到 access token：去详情里点「连接」扫码授权")
            header = str(auth.get("tokenHeader") or "Authorization")
            headers[header] = str(auth.get("tokenPrefix", "Bearer ")) + token
        # 填进 path 的参数不再重复塞进 body / query。
        body_args = {k: v for k, v in args.items() if k not in templated}
        body = None
        if method in ("POST", "PUT", "PATCH"):
            body = json.dumps(dict(body_args), ensure_ascii=False).encode("utf-8")
        elif body_args:
            url = url + ("&" if "?" in url else "?") + urllib.parse.urlencode(dict(body_args))
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=float(spec.get("timeout") or 120)) as resp:  # noqa: S310
                raw = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            blob = exc.read().decode("utf-8", "replace")
            return _fail(_map_error(manifest, exc.code, blob), _tail(blob) or f"HTTP {exc.code}")
        except urllib.error.URLError as exc:
            return _fail("UPSTREAM", f"连不上：{exc.reason}")
        try:
            return {"ok": True, "data": json.loads(raw)}
        except json.JSONDecodeError:
            return {"ok": True, "data": {"text": raw}}

    # ------------------------------------------------------------ 审计

    def _audit(self, cid: str, action: str, *, readonly: bool, ms: int, code: str) -> None:
        row = {
            "ts": _now(),
            "connector": cid,
            "action": action,
            "readonly": readonly,
            "ms": ms,
            "code": code,
        }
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

    def set_grant(self, cid: str, actor: str, actions: Iterable[str] | None = None) -> dict[str, Any]:
        """给某个 Bot / 组开某个连接器的动作白名单；actions 为空表示全开。"""
        handle = _conn_id(cid)
        if self.manifest(handle) is None:
            raise KeyError(f"没有装这个连接器：{handle}")
        data = self.grants()
        per = data.setdefault(handle, {})
        per[str(actor)] = [str(a) for a in (actions or [])]
        tmp = self.grants_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.grants_path)
        return {"ok": True, "id": handle, "actor": str(actor)}


# ------------------------------------------------------------------ 工具


def local_name(local: Mapping[str, Any] | None) -> str:
    return str((local or {}).get("name") or "")


def _inside(root: Path, rel: str) -> bool:
    """rel 是否落在包内（防 ../ 和绝对路径）。"""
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
    """包指纹：按相对路径 + 内容排序算，装到哪台机器都一样。"""
    h = hashlib.sha256()
    for item in sorted(p for p in path.rglob("*") if p.is_file()):
        rel = item.relative_to(path).as_posix()
        h.update(rel.encode("utf-8"))
        h.update(b"\0")
        h.update(_sha256_file(item).encode("ascii"))
    return h.hexdigest()


def _fill(template: str, args: Mapping[str, Any]) -> str:
    text = template
    for key, value in args.items():
        text = text.replace("{" + str(key) + "}", str(value))
    return text


def _tail(blob: str, size: int = 400) -> str:
    text = (blob or "").strip()
    return text[-size:] if len(text) > size else text


def _fail(code: str, message: str) -> dict[str, Any]:
    if code not in ERROR_CODES:
        code = "UPSTREAM"
    return {"ok": False, "error": {"code": code, "message": message}}


def _map_error(manifest: Mapping[str, Any], status: Any, blob: str) -> str:
    """上游怎么说，落回我们这六个码。清单里可以自己补映射。"""
    text = str(blob or "").lower()
    for needle, code in (manifest.get("errors") or {}).items():
        if str(needle).lower() in text:
            return str(code)
    if isinstance(status, int):
        if status == 401:
            return "AUTH_EXPIRED"
        if status == 403:
            return "PERM_DENIED"
        if status == 429:
            return "RATE_LIMIT"
        if status == 402:
            return "QUOTA"
    for needle, code in (
        ("quota", "QUOTA"),
        ("insufficient", "QUOTA"),
        ("rate limit", "RATE_LIMIT"),
        ("throttling", "RATE_LIMIT"),
        ("unauthorized", "AUTH_EXPIRED"),
        ("forbidden", "PERM_DENIED"),
    ):
        if needle in text:
            return code
    return "UPSTREAM"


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
        cid = str(payload.get("id") or "")
        try:
            if payload.get("ready"):
                # 这个入口以前能直接把状态刷成 ready——即梦「已就绪」和钉钉「已连接」
                # 都是这么造出来的。现在没有"人说连上了"这回事，只有证据。
                return _bad(ValueError("不再支持「点一下就算授权」：apikey 存完跑一次动作才算连上，oauth2 走浏览器回调"))
            if payload.get("clear"):
                return {"ok": True, **store.auth_clear(cid)}
            return {"ok": True, **store.auth_submit(cid, payload.get("fields") or {},
                                                     label=str(payload.get("label") or ""))}
        except (ValueError, KeyError) as exc:
            return _bad(exc)

    @app.post("/ai/connectors/auth/start", name="conn.auth.start")
    def conn_auth_start(payload: dict[str, Any]) -> Any:
        try:
            return store.oauth_start(str(payload.get("id") or ""))
        except (ValueError, KeyError) as exc:
            return _bad(exc)

    @app.get("/ai/connectors/auth/poll", name="conn.auth.poll")
    def conn_auth_poll(id: str = "") -> Any:
        return store.oauth_poll(id)

    @app.post("/ai/connectors/auth/cancel", name="conn.auth.cancel")
    def conn_auth_cancel(payload: dict[str, Any]) -> Any:
        return store.oauth_cancel(str(payload.get("id") or ""))

    @app.post("/ai/connectors/call", name="conn.call")
    def conn_call(payload: dict[str, Any]) -> Any:
        try:
            result = store.call(
                str(payload.get("id") or ""),
                str(payload.get("action") or ""),
                payload.get("args") or {},
            )
        except (ValueError, KeyError) as exc:
            return _bad(exc)
        return result

    @app.post("/ai/connectors/grant", name="conn.grant")
    def conn_grant(payload: dict[str, Any]) -> Any:
        try:
            return {"ok": True, **store.set_grant(
                str(payload.get("id") or ""),
                str(payload.get("actor") or ""),
                payload.get("actions") or [],
            )}
        except (ValueError, KeyError) as exc:
            return _bad(exc)


__all__ = [
    "ConnectorStore",
    "ERROR_CODES",
    "attach_connector_routes",
]
