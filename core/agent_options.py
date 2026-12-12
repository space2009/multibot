"""Agent 能力声明：该 Bot 的 CLI 支持哪些模型、哪些推理强度。

唯一归属（见总方案 §9.3）：
- 这个 Bot 由哪个 CLI 驱动 → bot.cliId（Bot 编辑页）
- 这次对话用哪个模型 → session.model（每次可调）
- 这次对话多用力 → session.effort（每次可调）

**档位不在这里写死。** 推理强度不是模型的固有属性，是 CLI 参数的属性，且每个
CLI 的名字和档位集合都不一样（claude `--effort low..max`、opencode 早期版本压根
没有这个参数）。所以这里只做两件事：

1. 按 CLI 声明真实参数名（``CLI_SPECS``），没声明就绝不拼参数；
2. 向 CLI 自己问模型清单与档位（``discover=True``），问不到就不提供。

2026-12-05 的教训：曾经写死四档 ``minimal/low/medium/high`` 并透传给所有 CLI，
结果 opencode 收到不存在的 ``--reasoning-effort`` 直接吐 help，claude 收到
``minimal`` 静默忽略（它只认 low/medium/high/xhigh/max）。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

AGENT_OPTIONS_PATH = "/ai/agent-options"

# 每个 CLI 的真实参数名。``effort_flag=None`` = 这个 CLI 没有强度档位，绝不拼。
# 只写**实测过**的：codex/gemini 在本机没装，参数名未经核实，一律不声明，
# 宁可少一个档位下拉，也不要再往命令行里塞它不认识的东西。
CLI_SPECS: dict[str, dict[str, Any]] = {
    "claude": {
        "model_flag": "--model",
        "effort_flag": "--effort",
        # 探测失败时的兜底：这几个值来自 `claude --effort bogus` 的报错原文
        "fallback_efforts": ["low", "medium", "high", "xhigh", "max"],
        "discover": "claude",
    },
    "opencode": {
        "model_flag": "--model",
        "effort_flag": None,  # v2.4.1 的 run 没有强度参数（强度在 model#variant 里）
        "fallback_efforts": [],
        "discover": "opencode",
    },
    "codex": {"model_flag": "-m", "effort_flag": None, "fallback_efforts": [], "discover": None},
    "gemini": {"model_flag": "--model", "effort_flag": None, "fallback_efforts": [], "discover": None},
    "aider": {"model_flag": "--model", "effort_flag": None, "fallback_efforts": [], "discover": None},
    "qwen": {"model_flag": "--model", "effort_flag": None, "fallback_efforts": [], "discover": None},
    # codebuddy 的 --model/--effort 来自 `codebuddy --help` 实测；
    # 清单不 spawn CLI，直接读安装包 product.json（见 _codebuddy_models）
    "codebuddy": {
        "model_flag": "--model",
        "effort_flag": "--effort",
        "fallback_efforts": [],
        "discover": "codebuddy",
    },
    # doubao 的 --model/--effort 来自 `doubao --help` 实测（2.38.4）；
    # 清单走 `doubao model list`，当前后端报 internal_error——探测层 fail-closed
    # 不造假（见 _doubao_models）
    "doubao": {
        "model_flag": "--model",
        "effort_flag": "--effort",
        "fallback_efforts": [],
        "discover": "doubao",
    },
}

# 默认不指定：跟随 CLI 自己的配置（~/.claude/settings.json、中转站默认等）。
DEFAULT_MODEL: str | None = None
# 默认强度 = 不传参数。
DEFAULT_EFFORT = ""

# 探测结果的缓存：开一次模型菜单就 spawn 一个 CLI 太贵，探到就留一会儿。
_DISCOVER_TTL_SEC = 300
_DISCOVER: dict[str, tuple[float, dict[str, Any]]] = {}

_MODEL_PATTERN = None  # 见 validate_model，延迟编译


def _cli_path(binary: str) -> str | None:
    """找 CLI 可执行文件；Windows 上 npm 装的是 .cmd，需要经 cmd.exe。"""
    return shutil.which(binary)


def _wrap(argv: list[str]) -> list[str]:
    if sys.platform != "win32" or not argv:
        return argv
    if argv[0].lower().endswith((".cmd", ".bat")):
        return [os.environ.get("COMSPEC", "cmd.exe"), "/c", *argv]
    return argv


def _run(argv: list[str], *, stdin_text: str = "", timeout: float = 25.0) -> str:
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    done = subprocess.run(
        _wrap(argv),
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=flags,
    )
    return done.stdout or ""


def _claude_models(binary: str) -> list[dict[str, Any]]:
    """问 claude 要模型清单：它在非交互模式支持 ``list_models`` 控制请求。

    返回的每个模型自带 ``supportsEffort`` 与 ``supportedEffortLevels``——
    这就是「模型自带的推理强度」，不用我们猜。
    """
    request = json.dumps(
        {
            "type": "control_request",
            "request_id": "trade-model-discovery",
            "request": {"subtype": "list_models"},
        }
    )
    out = _run(
        [binary, "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose"],
        stdin_text=request + "\n",
    )
    models: list[dict[str, Any]] = []
    detected = ""
    for line in out.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        if payload.get("type") != "control_response":
            continue
        body = (payload.get("response") or {}).get("response") or {}
        for raw in body.get("models") or []:
            if not isinstance(raw, dict):
                continue
            model_id = str(raw.get("value") or "").strip()
            # value=="default" 就是「跟随 CLI 默认」，界面上已经有这一项，不重复列；
            # 但它背后的真实模型名有用（"跟随 CLI 默认（Xing4.1-Preview[1m]）"）。
            if model_id == "default":
                detected = str(raw.get("resolvedModel") or raw.get("displayName") or "").strip()
                continue
            if not model_id or raw.get("disabled") is True:
                continue
            efforts = [str(x) for x in (raw.get("supportedEffortLevels") or []) if x]
            if raw.get("supportsEffort") is not True:
                efforts = []
            models.append(
                {
                    "id": model_id,
                    "label": str(raw.get("displayName") or model_id),
                    "note": str(raw.get("resolvedModel") or ""),
                    "efforts": efforts,
                    "defaultEffort": efforts[0] if efforts else "",
                }
            )
    # 中转站常把几个模型都解析成同一个名字，界面上会变成四个一样的选项；
    # 撞名时补上 CLI 的模型值，至少能区分。
    seen: dict[str, int] = {}
    for option in models:
        seen[option["label"]] = seen.get(option["label"], 0) + 1
    for option in models:
        if seen[option["label"]] > 1:
            option["label"] = f"{option['label']} · {option['id']}"
        if option["note"] == option["label"]:
            option["note"] = ""
    return {"models": models, "defaultModel": detected}


def _opencode_models(binary: str) -> list[dict[str, Any]]:
    """``opencode models`` 每行一个 ``provider/model``；老版本没有变体后缀。

    带 ``--standalone`` 查：不加它会顺手拉起常驻的 ``opencode serve --service``，
    只为了列个模型就留下一个守护进程不值当。
    """
    out = _run([binary, "models", "--standalone"], timeout=25.0)
    models: list[dict[str, Any]] = []
    for line in out.splitlines():
        text = line.strip()
        if not text or "/" not in text:
            continue
        model_id, _, variant = text.partition("#")
        efforts: list[str] = []
        existing = next((m for m in models if m["id"] == model_id), None)
        if variant:
            # 新版本把强度放在 #variant：同一个模型的不同变体，聚成档位
            if existing is not None:
                existing["efforts"].append(variant)
                continue
            efforts = [variant]
        models.append(
            {
                "id": model_id,
                "label": model_id,
                "note": "",
                "efforts": efforts,
                "defaultEffort": efforts[0] if efforts else "",
            }
        )
    return models


def _codebuddy_product_json(binary: str) -> str | None:
    """从 codebuddy 二进制回溯定位安装包里的 product.json。

    npm 全局装时 binary 在 node 根（``dev/node/codebuddy.CMD``），装在项目里时在
    ``node_modules/.bin``——两种都靠向上逐级找 ``node_modules/@tencent-ai/
    codebuddy-code/product.json``；binary 若直接躺在安装包内（``bin/codebuddy``）
    则该目录自身的 product.json 命中。找不到返回 None。

    独立成函数是为了让测试 monkeypatch 注入临时 product.json。
    """
    path = str(binary or "").strip()
    if not path:
        return None
    folder = os.path.dirname(os.path.abspath(path))
    for _ in range(8):
        for candidate in (
            os.path.join(folder, "node_modules", "@tencent-ai", "codebuddy-code", "product.json"),
            os.path.join(folder, "product.json"),
        ):
            if os.path.isfile(candidate):
                return candidate
        parent = os.path.dirname(folder)
        if parent == folder:
            break
        folder = parent
    return None


def _with_display_fields(model: dict[str, Any]) -> dict[str, Any]:
    """补上 GUI 模型下拉期望的 label/note 字段（不影响既有 id/efforts）。

    claude/opencode 的探测器原生返回 label/note；codebuddy/doubao 的来源只有
    name/credits。这里统一补齐，保证前端读 `item.label` 不空，同时保留原字段。
    """
    label = str(model.get("label") or "").strip()
    note = str(model.get("note") or "").strip()
    name = str(model.get("name") or "").strip()
    credits = str(model.get("credits") or "").strip()
    if not label:
        label = name or str(model.get("id") or "")
        if credits:
            label = f"{label} · {credits}"
    if not note:
        note = credits
    return {**model, "label": label, "note": note}


def _codebuddy_acp_probe(binary: str, *, timeout: float = 15.0) -> list[dict[str, Any]]:
    """codebuddy ACP：session/new 响应的 models.availableModels 是账号实时模型。

    Orca 的模型下拉就是这个数据源（带 credits 倍率与每模型 effortOptions）。
    spawn `--acp`，握手后解析；失败返回 []，由调用方兜底 product.json。
    """
    import threading

    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.Popen(
            [binary, "--acp"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
            creationflags=flags,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    lines: list[str] = []
    def _reader() -> None:
        try:
            for line in proc.stdout or ():
                lines.append(line)
                if len(lines) >= 60:
                    break
        except (OSError, ValueError):
            pass
    reader = threading.Thread(target=_reader, daemon=True)
    reader.start()
    try:
        assert proc.stdin is not None
        def _send(payload: dict[str, Any]) -> None:
            proc.stdin.write(json.dumps(payload) + "\n")  # type: ignore[union-attr]
            proc.stdin.flush()  # type: ignore[union-attr]
        _send({"jsonrpc": "2.0", "id": 1, "method": "initialize",
               "params": {"protocolVersion": 1, "clientInfo": {"name": "multibot", "version": "1"}}})
        time.sleep(1.5)
        _send({"jsonrpc": "2.0", "id": 2, "method": "session/new",
               "params": {"cwd": os.getcwd(), "mcpServers": []}})
        deadline = time.monotonic() + max(3.0, timeout - 2)
        while time.monotonic() < deadline:
            if any("availableModels" in line for line in lines):
                break
            time.sleep(0.15)
    except (OSError, ValueError, AssertionError, subprocess.SubprocessError):
        return []
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=2)
        except (OSError, subprocess.SubprocessError):
            try:
                proc.kill()
            except OSError:
                pass
    for line in lines:
        if "availableModels" not in line:
            continue
        try:
            payload = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        models = ((payload.get("result") or {}).get("models") or {}).get("availableModels")
        if not isinstance(models, list):
            continue
        out: list[dict[str, Any]] = []
        for item in models:
            if not isinstance(item, dict):
                continue
            model_id = str(item.get("modelId") or "").strip()
            if not model_id:
                continue
            name = str(item.get("name") or model_id)
            meta = item.get("_meta") if isinstance(item.get("_meta"), dict) else {}
            credits = str(meta.get("credits") or item.get("description") or "")
            efforts: list[str] = []
            for opt in meta.get("effortOptions") or []:
                if isinstance(opt, dict) and opt.get("value"):
                    efforts.append(str(opt["value"]))
            out.append(_with_display_fields(
                {"id": model_id, "name": name, "credits": credits, "efforts": efforts}
            ))
        if out:
            return out
    return []


def _codebuddy_models(binary: str) -> list[dict[str, Any]]:
    """优先 ACP 实时清单（与 Orca 一致），失败退回 product.json 静态清单。"""
    from_acp = _codebuddy_acp_probe(binary)
    if from_acp:
        return from_acp
    return _codebuddy_models_from_product(binary)


def _codebuddy_models_from_product(binary: str) -> list[dict[str, Any]]:
    """codebuddy 的模型清单随安装包走：读 product.json 的 ``models`` 数组。

    不 spawn CLI、不联网、不碰凭据。credits 倍率只是展示字段，绝不拼进 id——
    id 要能原样传给 ``--model``。任何一步失败（文件缺失 / JSON 坏 / 数组空）
    都返回 []，由 discover_models 统一退回静态空，绝不抛异常。
    """
    json_path = _codebuddy_product_json(binary)
    if json_path is None:
        return []
    try:
        with open(json_path, encoding="utf-8") as fh:
            payload = json.load(fh)
    except (OSError, ValueError):
        return []
    raw = payload.get("models") if isinstance(payload, dict) else None
    if not isinstance(raw, list):
        return []
    models: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        model_id = str(item.get("id") or "").strip()
        if not model_id:
            continue
        efforts: list[str] = []
        reasoning = item.get("reasoning")
        if isinstance(reasoning, dict):
            for level in reasoning.get("supportedEfforts") or []:
                text = str(level).strip()
                if text and text not in efforts:
                    efforts.append(text)
        models.append(
            _with_display_fields(
                {
                    "id": model_id,
                    "name": str(item.get("name") or model_id),
                    "credits": str(item.get("credits") or ""),
                    "efforts": efforts,
                }
            )
        )
    return models


# doubao 模型探测：`doubao model list` 非交互命令实测报 internal_error（TUI 正常），
# 故改走 ACP 协议——`doubao.exe acp serve` 的 session/new 响应 configOptions 里
# id="model" 的下拉就是账号真实可用模型（Orca 的 doubao bridge 同款做法）。
# 任何一步失败都 fail-closed 返回 []，不造假、不长时间阻塞。

def _doubao_exe_path(binary: str) -> str | None:
    """从 doubao PATH 脚本定位真正的 doubao.exe；找不到返回 None（可 monkeypatch）。"""
    if not binary:
        return None
    direct = Path(binary)
    if direct.is_file() and direct.suffix.lower() == ".exe":
        return str(direct)
    if sys.platform == "win32":
        app_root = os.environ.get("LOCALAPPDATA")
        if app_root:
            candidate = Path(app_root) / "doubao_cli" / "app" / "current" / "doubao.exe"
            if candidate.is_file():
                return str(candidate)
    # 通用：从 PATH 脚本所在 node_modules 回溯 appRoot
    try:
        which = shutil.which(binary)
    except (OSError, ValueError):
        which = None
    if which:
        folder = Path(which).resolve().parent
        for parent in (folder, *folder.parents):
            candidate = parent / "doubao_cli" / "app" / "current" / "doubao.exe"
            if candidate.is_file():
                return str(candidate)
    return None


def _doubao_acp_probe(exe: str, *, timeout: float = 15.0) -> list[dict[str, Any]]:
    """spawn doubao acp serve，握手后从 configOptions 提取真实模型列表。"""
    import threading

    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.Popen(
            [exe, "acp", "serve"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=flags,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    lines: list[str] = []

    def _reader() -> None:
        try:
            for line in proc.stdout or ():
                lines.append(line)
                if len(lines) >= 100:
                    break
        except (OSError, ValueError):
            pass

    reader = threading.Thread(target=_reader, daemon=True)
    reader.start()
    try:
        assert proc.stdin is not None
        def _send(payload: dict[str, Any]) -> None:
            proc.stdin.write(json.dumps(payload) + "\n")  # type: ignore[union-attr]
            proc.stdin.flush()  # type: ignore[union-attr]
        _send({"jsonrpc": "2.0", "id": 1, "method": "initialize",
               "params": {"protocolVersion": 1, "clientInfo": {"name": "multibot", "version": "1"}}})
        time.sleep(1.5)
        _send({"jsonrpc": "2.0", "id": 2, "method": "session/new",
               "params": {"cwd": os.getcwd(), "mcpServers": []}})
        deadline = time.monotonic() + max(3.0, timeout - 2)
        while time.monotonic() < deadline:
            if any("configOptions" in line for line in lines):
                break
            time.sleep(0.15)
    except (OSError, ValueError, AssertionError, subprocess.SubprocessError):
        return []
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=2)
        except (OSError, subprocess.SubprocessError):
            try:
                proc.kill()
            except OSError:
                pass
    for line in lines:
        if "configOptions" not in line:
            continue
        try:
            payload = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        options = (payload.get("result") or {}).get("configOptions") or []
        if not isinstance(options, list):
            continue
        model_entry = next((o for o in options if isinstance(o, dict) and o.get("id") == "model"), None)
        if not model_entry:
            continue
        choices = model_entry.get("options")
        if not isinstance(choices, list):
            continue
        # ACP 的强度档位是会话级的第二组 configOption（id="effort"）。之前只取了
        # model，导致 doubao 明明有 low/medium/high，界面上强度下拉却是空的。
        effort_entry = next((o for o in options if isinstance(o, dict) and o.get("id") == "effort"), None)
        levels: list[str] = []
        for level in (effort_entry or {}).get("options") or []:
            if isinstance(level, dict) and level.get("value"):
                text = str(level["value"]).strip()
                if text and text not in levels:
                    levels.append(text)
        out: list[dict[str, Any]] = []
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            model_id = str(choice.get("value") or "").strip()
            name = str(choice.get("name") or model_id).strip()
            if not model_id:
                continue
            out.append(
                _with_display_fields({"id": model_id, "name": name, "efforts": list(levels)})
            )
        if out:
            return {"models": out, "defaultModel": str(model_entry.get("currentValue") or "").strip()}
    return []


def _doubao_models(binary: str) -> list[dict[str, Any]]:
    """问 doubao 要真实模型清单：优先 ACP（可用），失败 fail-closed 返回 []。"""
    exe = _doubao_exe_path(binary)
    if exe is None:
        return []
    return _doubao_acp_probe(exe)


_DISCOVERERS = {
    "claude": _claude_models,
    "opencode": _opencode_models,
    "codebuddy": _codebuddy_models,
    "doubao": _doubao_models,
}


def _normalize_discovery(found: Any) -> tuple[list[dict[str, Any]], str]:
    """探测器统一形状：``[模型]`` 或 ``{"models": [...], "defaultModel": "..."}``。"""
    if isinstance(found, dict):
        models = [m for m in (found.get("models") or []) if isinstance(m, dict)]
        return models, str(found.get("defaultModel") or "").strip()
    if isinstance(found, list):
        return [m for m in found if isinstance(m, dict)], ""
    return [], ""


def discover_models(cli_id: str, *, force: bool = False) -> dict[str, Any] | None:
    """向 CLI 问一次模型/档位；问不到返回 None（调用方退回静态声明）。"""
    spec = CLI_SPECS.get(cli_id)
    if not spec or not spec.get("discover"):
        return None
    now = time.monotonic()
    hit = _DISCOVER.get(cli_id)
    if hit is not None and not force and now - hit[0] < _DISCOVER_TTL_SEC:
        return hit[1]
    binary = _cli_path(str(spec.get("discover")))
    if binary is None:
        binary = _cli_path(cli_id)
    if binary is None:
        return None
    try:
        models, detected = _normalize_discovery(_DISCOVERERS[spec["discover"]](binary))
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if not models:
        return None
    payload = {
        "models": models,
        "source": "cli",
        "discoveredAt": time.time(),
        "defaultModel": detected,
    }
    _DISCOVER[cli_id] = (now, payload)
    return payload


def get_capabilities(cli_id: str, *, discover: bool = False) -> dict[str, Any]:
    """该 CLI 的能力声明。

    ``discover=False``（默认）只回静态声明，不 spawn 进程——CLI 扫描每轮都会调它。
    打开模型菜单时传 ``discover=True``，此时尽力向 CLI 问真实清单，失败就退回静态。
    """
    spec = CLI_SPECS.get(cli_id) or {}
    fallback_efforts = list(spec.get("fallback_efforts") or [])
    model_options: list[dict[str, Any]] = []
    source = "static"
    detected_default = ""
    if discover:
        found = discover_models(cli_id)
        if found is not None:
            model_options = list(found["models"])
            source = str(found["source"])
            detected_default = str(found.get("defaultModel") or "")
    efforts: list[str] = []
    for option in model_options:
        for level in option.get("efforts") or []:
            if level not in efforts:
                efforts.append(level)
    if not model_options:
        efforts = fallback_efforts
    return {
        "models": [option["id"] for option in model_options],
        "modelOptions": model_options,
        "efforts": efforts,
        "defaultModel": DEFAULT_MODEL,
        "defaultEffort": DEFAULT_EFFORT,
        "effortFlag": spec.get("effort_flag"),
        "source": source,
        "detectedModel": detected_default,
        "detectedLabel": _label_of(model_options, detected_default),
    }


def _label_of(options: list[dict[str, Any]], model_id: str) -> str:
    """探测到的默认模型 id 翻成人看的名字（"9" → "Auto"）。"""
    if not model_id:
        return ""
    for option in options:
        if str(option.get("id") or "") == model_id:
            return str(option.get("label") or option.get("name") or model_id)
    return model_id


def effort_args(cli_id: str, effort: str | None, model: str | None = None) -> list[str]:
    """把 effort 翻成该 CLI 的真实参数；这个 CLI 没有强度参数就返回空。

    认不出来的 CLI 一律不传——多传一个不认识的 flag 会让整个 CLI 拒绝启动
    （opencode 会直接打 help），比「强度没生效」严重得多。
    """
    text = str(effort or "").strip()
    if not text:
        return []
    spec = CLI_SPECS.get(cli_id) or {}
    flag = spec.get("effort_flag")
    if not flag:
        return []
    if model:
        options = (discover_models(cli_id) or {}).get("models") or []
        for option in options:
            if option.get("id") != model:
                continue
            # 这个模型没有这档（比如 haiku 压根不支持强度）就别硬塞
            if text not in (option.get("efforts") or []):
                return []
            break
    return [str(flag), text]


def validate_model(cli_id: str, model: str) -> bool:
    """空 model = 不指定，用 CLI 自己的配置；非空只校验形状，不比对清单。

    清单也不可靠（套餐/中转决定可用模型），所以放行任何形状合法的名字，
    真不可用由 provider 明确报错，比我们猜错拦下来更有信息量。
    """
    global _MODEL_PATTERN
    if _MODEL_PATTERN is None:
        import re

        _MODEL_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@#+-]{0,79}$")
    if not model or not model.strip():
        return True
    return bool(_MODEL_PATTERN.match(model.strip()))


def validate_effort(cli_id: str, effort: str) -> bool:
    """effort 必须是这个 CLI（探测到的或兜底的）档位之一；空 = 不传，永远合法。"""
    if not effort:
        return True
    caps = get_capabilities(cli_id, discover=True)
    return effort in (caps.get("efforts") or [])


def attach_agent_options_routes(app: Any, *, bot_store: Any) -> None:
    """挂载 GET /ai/agent-options?botId=...

    返回该 Bot 绑定的 CLI 支持的真实模型与档位。前端不硬编码，
    连「哪些档位有效」也由这里说了算。
    """

    @app.get(AGENT_OPTIONS_PATH, name="ai.agent_options")
    def agent_options(botId: str = "", cliId: str = "") -> dict[str, Any]:
        bot = bot_store.get(botId) if botId else None
        cli_id = str(bot.get("cliId") or "") if isinstance(bot, dict) else ""
        # 编辑器里 Bot 还没保存，只有 cliId：让「选哪个 CLI」就能立刻拿到它的模型清单。
        if not cli_id:
            cli_id = str(cliId or "").strip()
        caps = get_capabilities(cli_id, discover=True)
        return {
            "cli": cli_id,
            "models": caps["models"],
            "modelOptions": caps["modelOptions"],
            "efforts": caps["efforts"],
            "defaultModel": caps["defaultModel"],
            "defaultEffort": caps["defaultEffort"],
            "detectedModel": caps["detectedModel"],
            "detectedLabel": caps["detectedLabel"],
            "source": caps["source"],
        }


__all__ = [
    "AGENT_OPTIONS_PATH",
    "CLI_SPECS",
    "DEFAULT_EFFORT",
    "attach_agent_options_routes",
    "discover_models",
    "effort_args",
    "get_capabilities",
    "validate_effort",
    "validate_model",
]
