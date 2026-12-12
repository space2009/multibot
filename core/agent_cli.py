"""本机 Agent CLI 发现：扫 PATH 与常见安装目录，探版本，结果短时缓存。

边界：
- 只读元信息。除了 `<cli> --version` 这一个探测命令，不执行任何其它本地命令；
  前端只能传 ``id``，**不接受**前端传任意可执行路径（路径必须来自本扫描器）。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

from .agent_options import get_capabilities

LIST_PATH = "/ai/cli"
SCAN_PATH = "/ai/cli/scan"

DEFAULT_TTL_SEC = 60.0
PROBE_TIMEOUT_SEC = 3.0
# 并发别开太大：npm 下的 .cmd 每次都要拉一个 node 冷启动，
# 8 路并发时磁盘竞争反而让本来 0.2s 的探测拖到 2s 以上。
PROBE_WORKERS = 4

# 豆包运行时目录里的包装脚本不是用户装的 CLI，扫到只会误报，直接跳过。
# 注意：不能屏蔽裸 "doubao"——用户真实装的 doubao CLI（dev/node/doubao.cmd）
# 路径里就含 doubao，会被误杀。运行时目录靠 sandbox_runtime 这个具体片段识别。
_IGNORED_PATH_PARTS = ("sandbox_runtime", "copilot-shim")

# 已知 Agent CLI 名单（id → 展示名）。只认这份名单，
# 避免把 tcb / cloudbase 这类云开发工具或普通命令行工具混进来。
KNOWN_CLIS: tuple[tuple[str, str], ...] = (
    ("claude", "Claude Code"),
    ("codex", "Codex CLI"),
    ("gemini", "Gemini CLI"),
    ("qwen", "Qwen Code"),
    ("opencode", "OpenCode"),
    ("codebuddy", "CodeBuddy"),
    ("copilot", "GitHub Copilot CLI"),
    ("aider", "Aider"),
    ("crush", "Crush"),
    ("dsh", "DeepSeek Harness"),
    ("doubao", "豆包 CLI"),
    ("freebuff", "Freebuff"),
    ("kiro", "Kiro CLI"),
    ("mimo", "MiMo CLI"),
    ("zcode", "ZCode"),
    ("kilo", "Kilo"),
    ("kilocode", "Kilo Code"),
    ("iflow", "iFlow"),
    ("openclaw", "OpenClaw"),
    ("goose", "Goose"),
    ("amp", "Amp"),
    ("cursor-agent", "Cursor Agent"),
    ("rea", "Rea Agents"),
)

# CLI id 与真实可执行名不同的少数几个（Kiro 的 MSI 装出来叫 kiro-cli）
BIN_NAMES: dict[str, str] = {"kiro": "kiro-cli"}


def bin_of(cli_id: str) -> str:
    return BIN_NAMES.get(cli_id, cli_id)

_VERSION_RE = re.compile(r"(\d+\.\d+(?:\.\d+)?)")

_NO_WINDOW = 0
if sys.platform == "win32":  # pragma: no cover - 平台相关
    _NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


@dataclass(frozen=True)
class CliInfo:
    id: str
    name: str
    path: str
    version: str | None
    ok: bool
    reason: str | None
    source: str

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _candidate_dirs() -> list[Path]:
    """常见安装目录。只会读文件名，不去执行目录里的东西。"""
    home = Path.home()
    dirs: list[Path] = []
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        localappdata = os.environ.get("LOCALAPPDATA")
        if appdata:
            dirs.append(Path(appdata) / "npm")
        if localappdata:
            dirs.append(Path(localappdata) / "Programs")
            dirs.append(Path(localappdata) / "Microsoft" / "WinGet" / "Packages")
            dirs.append(Path(localappdata) / "Microsoft" / "WindowsApps")
    else:  # pragma: no cover - POSIX
        dirs.extend(
            [
                Path("/usr/local/bin"),
                Path("/opt/homebrew/bin"),
                home / ".local" / "bin",
                home / ".npm-global" / "bin",
            ]
        )
    return [d for d in dirs if d.is_dir()]


def _which(name: str) -> str | None:
    """定位可执行文件。

    Windows 上同名条目可能同时存在 ``.cmd`` 与 ``.ps1``：``.ps1`` 交给子进程会卡住，
    所以一旦命中 ``.ps1`` 就优先换成同目录的 ``.cmd`` / ``.exe``。
    """
    found = shutil.which(name)
    if not found:
        return None
    suffix = Path(found).suffix.lower()
    if suffix == ".ps1":
        base = Path(found).with_suffix("")
        for alt in (".cmd", ".exe", ".bat"):
            candidate = Path(f"{base}{alt}")
            if candidate.is_file():
                return str(candidate)
        return None
    return found


def _ignored(path: str) -> bool:
    lowered = path.replace("\\", "/").lower()
    return any(part in lowered for part in _IGNORED_PATH_PARTS)


def _probe(path: str) -> tuple[str | None, str | None]:
    """跑一次 `<cli> --version`。超时/失败都给出可读原因，不抛异常。"""
    try:
        proc = subprocess.run(
            [path, "--version"],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=PROBE_TIMEOUT_SEC,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=_NO_WINDOW,
            shell=False,
        )
    except subprocess.TimeoutExpired:
        return None, f"--version 超时（>{PROBE_TIMEOUT_SEC}s）"
    except OSError as exc:
        return None, f"无法执行：{exc.strerror or exc}"
    text = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
    if proc.returncode != 0 and not text:
        return None, f"--version 退出码 {proc.returncode}"
    match = _VERSION_RE.search(text)
    if not match:
        first = text.splitlines()[0] if text else ""
        return None, f"读不出版本号：{first[:60] or '无输出'}"
    return match.group(1), None


class AgentCliScanner:
    """扫描本机 Agent CLI；结果带 TTL 缓存，避免每次开页都探版本。"""

    def __init__(self, ttl_sec: float = DEFAULT_TTL_SEC) -> None:
        self.ttl_sec = float(ttl_sec)
        self._cache: dict[str, Any] | None = None
        self._cached_at = 0.0

    def scan(self, *, force: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        if not force and self._cache is not None and (now - self._cached_at) < self.ttl_sec:
            return self._cache

        started = time.monotonic()
        found: dict[str, tuple[str, str]] = {}  # id -> (path, source)
        bin_to_id = {bin_of(cid): cid for cid, _ in KNOWN_CLIS}

        for cli_id, _label in KNOWN_CLIS:
            path = _which(bin_of(cli_id))
            if path and not _ignored(path):
                found[cli_id] = (path, "path")

        # 目录扫描：新装的 CLI 常落在这些目录，而当前进程的 PATH 还没刷新
        #（MSI/安装脚本改的是系统变量）。所以要直接看目录，并往里多探一层子目录。
        patterns = ("*.cmd", "*.exe", "*/bin/*.exe", "*/bin/*.cmd", "*/*.exe", "*/*.cmd")
        for directory in _candidate_dirs():
            entries: list[Path] = []
            for pattern in patterns:
                try:
                    entries.extend(directory.glob(pattern))
                except OSError:
                    continue
            for entry in entries:
                cli_id = bin_to_id.get(entry.stem.lower())
                if not cli_id or cli_id in found:
                    continue
                if _ignored(str(entry)):
                    continue
                found[cli_id] = (str(entry), "dir-scan")

        labels = dict(KNOWN_CLIS)
        items: list[CliInfo] = []
        with ThreadPoolExecutor(max_workers=PROBE_WORKERS) as pool:
            futures = {
                cli_id: pool.submit(_probe, path) for cli_id, (path, _src) in found.items()
            }
            for cli_id, (path, source) in sorted(found.items()):
                version, reason = futures[cli_id].result()
                items.append(
                    CliInfo(
                        id=cli_id,
                        name=labels.get(cli_id, cli_id),
                        path=path,
                        version=version,
                        ok=version is not None,
                        reason=reason,
                        source=source,
                    )
                )

        elapsed_ms = int((time.monotonic() - started) * 1000)
        clis_with_caps: list[dict[str, Any]] = []
        for item in items:
            d = item.as_dict()
            d["capabilities"] = get_capabilities(item.id)
            clis_with_caps.append(d)
        payload = {
            "clis": clis_with_caps,
            "count": len(items),
            "okCount": sum(1 for item in items if item.ok),
            "scannedAt": datetime.now(timezone.utc).isoformat(),
            "elapsedMs": elapsed_ms,
            "ttlSec": self.ttl_sec,
        }
        self._cache = payload
        self._cached_at = time.monotonic()
        return payload

    def known_paths(self) -> set[str]:
        """当前扫描结果里的合法可执行路径集合（用于后续调用前的白名单校验）。"""
        self.scan()
        return {item["path"] for item in (self._cache or {}).get("clis", [])}

    def known_ids(self) -> set[str]:
        """当前扫描结果里已装上的 CLI id 集合。"""
        self.scan()
        return {item["id"] for item in (self._cache or {}).get("clis", [])}

    def find(self, cli_id: str) -> Mapping[str, Any] | None:
        self.scan()
        for item in (self._cache or {}).get("clis", []):
            if item["id"] == cli_id:
                return item
        return None


def attach_agent_cli_routes(
    app: Any, *, scanner: AgentCliScanner, manager: Any | None = None
) -> None:
    """挂载 CLI 发现端点：纯读本机元信息，不执行除 --version 外的命令。

    传了 ``manager`` 就顺带带上"哪些 CLI 没装但能一键装"（``missing``）。
    """

    def _payload(payload: dict[str, Any]) -> dict[str, Any]:
        if manager is None:
            return payload
        from .cli_install import missing_payload

        out = dict(payload)
        out.update(missing_payload({item["id"] for item in payload.get("clis", [])}, manager))
        return out

    @app.get(LIST_PATH, name="ai.cli.list")
    def ai_cli_list() -> dict[str, Any]:
        return _payload(scanner.scan())

    @app.post(SCAN_PATH, name="ai.cli.scan")
    def ai_cli_scan() -> dict[str, Any]:
        return _payload(scanner.scan(force=True))


__all__ = ["AgentCliScanner", "CliInfo", "KNOWN_CLIS", "attach_agent_cli_routes"]
