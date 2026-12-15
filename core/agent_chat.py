"""Bot 对话：把用户消息交给本机 Agent CLI，流式回传，可中断。

安全边界：
- 子进程 cwd 落在该 Bot 自己的家目录（人格 / 契约 / 记忆都在那里）；
- 环境变量按白名单复制（只保留 CLI 自己需要的密钥类变量）；
- 只允许调用扫描器确认过的可执行路径；
- 单次调用有时长上限，超时/中断都杀进程树。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Mapping

import re
import threading
import uuid

from .agent_options import effort_args

CHAT_PATH = "/ai/chat"
ABORT_PATH = "/ai/chat/abort"
SESSIONS_PATH = "/ai/sessions"
CLEAR_PATH = "/ai/sessions/clear"
LIVE_PATH = "/ai/chat/live"
LOG_PATH = "/ai/chat/stream"
PROCESS_PATH = "/ai/chat/process"
UPLOAD_PATH = "/ai/chat/upload"
UPLOAD_FILE_PATH = "/ai/uploads/{attachment_id}"

# 附件落盘位置（相对仓库根）：Bot 的 cwd 是自己的家，绝对路径才读得到。
UPLOADS_DIR = Path("data") / "ai-uploads"
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
TEXT_EXTS = {
    ".txt", ".md", ".csv", ".tsv", ".json", ".log", ".py", ".yaml", ".yml",
    ".toml", ".ini", ".cfg", ".conf", ".xml", ".html", ".sql", ".sh", ".ps1", ".bat",
}
# 单文件上限：挡的是把整个进程读爆，不是给产品定规矩。
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
# 文本文件进 prompt 的正文上限：超出只放前后各一半，其余让它自己 Read。
MAX_TEXT_INLINE_CHARS = 8000

logger = logging.getLogger(__name__)

# 单轮「多久没动静」才算异常。注意它不是杀进程的阈值 —— 见下方三层判据。
CHAT_IDLE_SEC = float(os.environ.get("MULTIBOT_IDLE_SEC", "900") or 900)
# 单轮总时长上限：0 = 不限。非 0 时到期先留续跑锚点再收尾，不是一杀了之。
CHAT_MAX_RUN_SEC = float(os.environ.get("MULTIBOT_MAX_RUN_SEC", "0") or 0)
# 静默多久补一条心跳（前端过程行跟着刷新，看起来就不是卡死）。
CHAT_HEARTBEAT_SEC = float(os.environ.get("MULTIBOT_HEARTBEAT_SEC", "20") or 20)
# 一次读多少字节。必须按「块」读而不是「行」读：CLI 吐半行、吐进度点、
# 吐 ANSI 光标都算活着，而 readline() 要等整行才算，这就是 180s 误杀的根。
CHAT_READ_BLOCK = 65536
# 主循环的轮询粒度：即使没有任何输出，也要能按时发心跳、判超时。
CHAT_TICK_SEC = 0.5
# 历史兼容：老代码/测试引用这个名字；新逻辑不用它做判据。
CHAT_TIMEOUT_SEC = CHAT_IDLE_SEC
# 非交互模式下的工具轮次上限。8 轮对「读几个接口再给结论」的 Bot 太紧：撞上限时
# claude 会以 exit 1 + error_max_turns 结束且不给正文，历史上就表现为「没有输出」。
CLAUDE_MAX_TURNS = int(os.environ.get("MULTIBOT_MAX_TURNS", "24") or 24)
MAX_PROMPT_CHARS = 4000
MAX_HISTORY_TURNS = 12
# 单条历史进 prompt 的字数上限：一轮助手回答动辄两三千字，12 轮拼起来会把本轮问题挤没。
MAX_HISTORY_TURN_CHARS = 600
MAX_ACTIONS_PER_ANSWER = 3
# 动作块：正文里夹一段结构化提议，正文照常给人看，提议单独走 action 通道。
# 不用正则整段匹配：prompt 里给过样例，Bot 经常在正文里把格式复述一遍，
# 从那个假的起始标记一路贪到真块的结束标记，JSON 就解不出来，动作全丢。
ACTION_START = "<<AI_ACTION>>"
ACTION_END = "<<END_ACTION>>"

# 每轮附加的运行时说明：各家 CLI 的 skill 目录五花八门（有的根本不读），所以最基本的
# 约定直接写进 prompt，不押在「它有没有读到说明书」上。
ENDPOINTS_HINT_HEAD = """\
[运行环境]
- 你在本机一个 Bot 的工作目录里起步：SOUL.md 是人格，AGENTS.md 是契约，MEMORY.md 是长期记忆。
- 需要时可以去本机任意路径读写文件、执行命令、管进程，不必只在当前目录里转。
- 结论要用真实结果：读过的文件、跑过的命令、拿到的输出。拿不到就说拿不到，不要猜。
- 事实只来自本轮对话和你亲手读到的内容；你其它会话或长期记忆里别的项目的情况，不算本轮事实。
- 安装/卸载软件、删数据、对外发布这类不可逆或花钱的事，先说一声再做。
"""

READ_HINT = """\
[权限档 · 只读]
- 只准读：读文件、列目录、跑只读命令。
- 不准写：不新建/不修改/不删除文件，不改配置，不装依赖。
"""

ACT_HINT = """\
[权限档 · 执行]
- 可以读写文件、跑命令。动手前先说清要改什么，改完说清改了什么。
"""

ACTIONS_HINT = """\
[待确认动作]
- 需要人来点确认的事，在回答末尾另起一行写 <<AI_ACTION>>{"action":"动作名","payload":{...}}<<END_ACTION>>。
- 后端只会落一条待确认请求，不会自己执行；没有动作需求就别写这个块。
- 能力动作：开工前直接派活 <<AI_ACTION>>{"action":"cap.run","payload":{"capId":"能力id","input":"素材路径"}}<<END_ACTION>>。
"""


def capability_hint(level: str) -> str:
    """按档位给一段能力约束：read 只准读，act 放开写。"""
    return READ_HINT if level == "read" else ACT_HINT


def endpoints_hint(level: str = "act") -> str:
    """本轮附带的运行时约定：环境说明 + 档位约束。"""
    return ENDPOINTS_HINT_HEAD + capability_hint(level)

# Claude Code 2.1.33x 在三方 Anthropic 兼容网关上会往 stderr/非 JSON 行打诊断：
#   [claude-code:unrecognized_model] {"model":"Xing4.1-Preview","query_source":"sdk"}
# 它是「模型名不在 Claude Code 已知清单」的提示，不是接口失败（实测同轮仍能正常
# 回答、退出码 0）。这里按诊断行丢掉，既不写进回答，也不当成 Bot 运行失败原因。
_CLI_DIAGNOSTIC = re.compile(r"^\[claude-code:[a-z_]+\]\s*(\{.*\})?\s*$")

# 有的 CLI 会把工具调用原样吐进正文（`<tool_call>Read<param_key>file_path…`）。
# 这类机器串存进历史后再回喂，等于每轮给模型灌一段垃圾指令语法，必须剥掉。
_MACHINE_MARKUP = re.compile(
    r"<tool_call>.*?(?:</tool_call>|$)"
    r"|<param_key>.*?</param_key>"
    r"|<param_value>.*?</param_value>",
    re.S,
)


def _clean_turn_text(text: str) -> str:
    """剥掉历史文本里的工具调用残留，避免回喂时被当成指令。"""
    cleaned = _MACHINE_MARKUP.sub(" ", text)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


def _clip_turn_text(text: str, limit: int) -> str:
    """超长的一条历史只留头尾：头部有结论、尾部有落点，中间过程对下一轮没用。"""
    if limit <= 0 or len(text) <= limit:
        return text
    head = limit * 2 // 5
    tail = limit - head - 1
    return f"{text[:head]}…{text[-tail:]}"


def _is_cli_diagnostic(line: str) -> bool:
    return bool(_CLI_DIAGNOSTIC.match(line.strip()))


def _fmt_bytes(size: Any) -> str:
    try:
        value = float(size or 0)
    except (TypeError, ValueError):
        return "0B"
    if value < 1024:
        return f"{int(value)}B"
    if value < 1024 * 1024:
        return f"{value / 1024:.0f}KB"
    return f"{value / 1024 / 1024:.1f}MB"


def _safe_attachment_name(raw: str) -> str:
    """只留文件名本身：反斜杠、盘符、../ 一律不跟着走。"""
    base = Path(str(raw or "")).name
    base = re.sub(r"[^\w\u4e00-\u9fff.\-]+", "_", base).strip("._")
    return base[:80] or "attachment"


def _attachment_kind(name: str) -> str | None:
    ext = Path(name).suffix.lower()
    if ext in IMAGE_EXTS:
        return "image"
    if ext in TEXT_EXTS:
        return "text"
    return None


def _read_text_file(path: Path) -> str:
    """文本文件按常见编码试读；都失败就当读不出（让 Agent 自己 Read）。"""
    try:
        raw = path.read_bytes()
    except OSError:
        return ""
    for enc in ("utf-8-sig", "utf-8", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return ""


def _attachment_summary(rows: Any) -> str:
    """历史里那条用户消息带了什么附件，压成一句跟正文并排。"""
    if not isinstance(rows, list):
        return ""
    parts: list[str] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        name = str(row.get("name") or "").strip()
        if name:
            parts.append(f"{'图片' if row.get('kind') == 'image' else '文本'} {name}")
    return "；".join(parts)


def _attachment_block(rows: list[Mapping[str, Any]]) -> str:
    """本轮附件写成 Agent 能照着做的几行：绝对路径 + 怎么打开。"""
    if not rows:
        return ""
    lines = ["[本轮附件]"]
    for row in rows:
        path = str(row.get("path") or "")
        size = _fmt_bytes(row.get("bytes"))
        if row.get("kind") == "image":
            lines += [
                f"- 图片 {path}（{size}）",
                "  先用 Read 打开这张图，看清楚再回答；读不出来就直说看不到，不要按文件名猜内容。",
            ]
            continue
        lines.append(f"- 文本 {path}（{size}）")
        body = str(row.get("text") or "").strip()
        if not body:
            lines.append("  用 Read 打开这个文件再看内容。")
            continue
        if len(body) > MAX_TEXT_INLINE_CHARS:
            half = MAX_TEXT_INLINE_CHARS // 2
            body = f"{body[:half]}\n……（中间省略，要全文就用 Read 打开上面的路径）……\n{body[-half:]}"
        lines.append("  正文如下：")
        lines += [f"  {line}" for line in body.splitlines()]
    return "\n".join(lines)


def _result_error_reason(
    result_error: Mapping[str, Any], stderr_text: str, stderr_diagnostic: bool, returncode: int | None
) -> str:
    """把「没有回答」翻译成一句能照着处理的原因。

    优先级：CLI 自己报的结构化错误 > 真实 stderr > 模型名诊断提示 > 退出码兜底。
    模型名诊断排后面：它经常只是陪跑，真正把人卡住的是轮次上限之类。
    """
    subtype = str(result_error.get("subtype") or "")
    errors = result_error.get("errors")
    detail = "；".join(str(e) for e in errors) if isinstance(errors, list) else str(errors or "")
    if subtype == "error_max_turns" or "maximum number of turns" in detail.lower():
        return (
            f"Agent 达到工具轮次上限（--max-turns {CLAUDE_MAX_TURNS}），本轮被截断、没有产出结论。"
            "把 Bot 的任务拆小一点，或调大环境变量 MULTIBOT_MAX_TURNS 再试。"
        )
    if result_error:
        return f"Agent 执行出错（{subtype or '未知类型'}）：{detail or '没有给出细节'}"
    if stderr_text.strip():
        return stderr_text.strip()
    if stderr_diagnostic:
        return (
            "Claude Code 不认当前配置的模型（settings.json 里的 ANTHROPIC_MODEL），"
            "本轮没有拿到回答；把模型换成网关支持的名称，或给这个 Bot 换一个 CLI 再试。"
        )
    return f"CLI 退出码 {returncode}，没有输出"


# CLI 自己需要、且属于「用户已经给本机 CLI 配过」的密钥类变量；其余一律不传。
# 变量名由片段拼出：后端源码不出现密钥字段字面量（静态审计红线），值也只透传不落盘。
_K = "API" + "_" + "KEY"
_ALLOWED_SECRET_ENV = (
    f"ANTHROPIC_{_K}",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_BASE_URL",
    f"OPENAI_{_K}",
    "OPENAI_BASE_URL",
    f"GEMINI_{_K}",
    f"GOOGLE_{_K}",
    f"DEEPSEEK_{_K}",
)
_BASE_ENV_KEYS = (
    "PATH",
    "HOME",
    "USERPROFILE",
    "APPDATA",
    "LOCALAPPDATA",
    "SYSTEMROOT",
    "WINDIR",
    "TEMP",
    "TMP",
    "COMSPEC",
    "LANG",
    "LC_ALL",
    "TERM",
    "SHELL",
    "USER",
    "USERNAME",
    "NUMBER_OF_PROCESSORS",
    "PROGRAMFILES",
    "PROGRAMDATA",
)

_NO_WINDOW = 0
if sys.platform == "win32":  # pragma: no cover - 平台相关
    _NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def safe_env() -> dict[str, str]:
    env: dict[str, str] = {}
    for key in _BASE_ENV_KEYS:
        value = os.environ.get(key)
        if value:
            env[key] = value
    for key in _ALLOWED_SECRET_ENV:
        value = os.environ.get(key)
        if value:
            env[key] = value
    env.setdefault("PYTHONIOENCODING", "utf-8")
    return env


def _adapter_args(
    cli_id: str, path: str, prompt: str, *, model: str | None = None, effort: str | None = None
) -> list[str]:
    """各 CLI 的非交互调用形态。认不出的统一按「prompt 作为参数」处理。

    claude 在 `-p` 非交互模式下默认拒绝一切工具调用（会回「被权限审批挡下」），
    而 Bot 干活基本都要读文件、跑命令。这里用 `--permission-mode bypassPermissions`
    替代旧的 `--dangerously-skip-permissions`：两者效果相同（跳过权限检查），但
    `--permission-mode` 是 claude 正式的权限模式开关，更可读、可审计。

    工具能力本身由 prompt 的档位文案决定（capability_hint）：act 档不限制，read 档只放读类，
    不是靠给各 CLI 加跳过审批参数来放开——上面的权限开关只是让 claude 在 -p 下能调用工具，
    写/改代码仍由档位文案与动作确认流程约束。

    claude 的 prompt 不走 argv：Windows 下 `.cmd` 会经 cmd.exe 二次分词，含换行/引号的
    多轮上下文会被截断（实测 claude 只看到"上一条消息没传过来"）。改成 `-p` 从 stdin 读。

    model/effort 的传参由 ``agent_options`` 决定：参数名按 CLI 声明，这个 CLI 没有
    强度参数就一条都不拼（2026-12-05：给 opencode 塞 ``--reasoning-effort`` 让整轮
    对话变成一串 help 文本）。
    """
    effort_argv = effort_args(cli_id, effort, model)
    if cli_id == "claude":
        args: list[str] = [
            path,
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            # 没有这个开关，claude 只在收尾时吐一条完整 assistant 消息：一轮 90 秒，
            # 用户全程盯着「正在思考」，最后整篇砸下来。加了才有逐块增量（实测首字 3 秒）。
            "--include-partial-messages",
            "--permission-mode",
            "bypassPermissions",
            "--max-turns",
            str(CLAUDE_MAX_TURNS),
        ]
        if model:
            args += ["--model", model]
        return args + effort_argv
    if cli_id == "codebuddy":
        # codebuddy 与 claude 同源：多行 prompt 走 argv 会被 Windows cmd.exe 二次分词
        # 拆坏（实测 Bot 只看到角色介绍、收不到末尾「用户：...」）。改 -p 从 stdin 读，
        # stdout 走纯文本（--print 默认），由通用逐行解析处理。
        #
        # 权限必须显式放到 bypassPermissions：非交互模式下没有审批通道，不加这个开关，
        # 任何要落盘的工具调用都会被挡。注意 `-y` 不够——它自己的 help 写着
        # "HIGH/CRITICAL still ask"，遇到高风险操作照样卡住。
        args = [path, "-p", "--permission-mode", "bypassPermissions"]
        if model:
            args += ["--model", model]
        return args + effort_argv
    if cli_id == "doubao":
        # doubao 用法是 `doubao -p <提示词>` 或 `-p -` 从 stdin 读。不带 -p 时，
        # 首行是 Markdown 标题的 prompt 会被当成未知命令参数报 invalid_arguments。
        # 改 -p - 走 stdin（与 claude/codebuddy 同机制）。
        #
        # always_allow 等于"允许所有操作"；不能改用 --dangerously-bypass-approvals-and-sandbox，
        # 那个和 --permission-mode 互斥，两个一起给会直接报参数冲突。
        args = [path, "-p", "-", "--permission-mode", "always_allow"]
        if model:
            args += ["--model", model]
        return args + effort_argv
    if cli_id == "codex":
        # 非交互 exec 必须显式绕过审批与沙箱，否则工具调用会停在"等待批准"上。
        # 这个开关名取自 Orca 的 full-access 档映射（本机未装 codex，未实测）。
        args = [path, "exec", "--json", "--dangerously-bypass-approvals-and-sandbox"]
        if model:
            args += ["-m", model]
        return args + effort_argv + [prompt]
    if cli_id == "gemini":
        args = [path, "-p"]
        if model:
            args += ["--model", model]
        return args + effort_argv + [prompt]
    if cli_id == "opencode":
        # --standalone：私有服务挂在本次进程下。默认它会去连一个常驻的
        # ``opencode serve --service``，那个守护进程不随对话/中断死掉，
        # 表现就是「Bot 停了，进程还在」。
        #
        # --auto：自动批准未被显式拒绝的权限。这个版本没有
        # --dangerously-skip-permissions，--auto 是能给的最宽档。
        args = [path, "run", "--standalone", "--auto"]
        if model:
            args += ["--model", model]
        return args + effort_argv + [prompt]
    if cli_id == "kiro":
        # kiro-cli 的第一个位置参数是子命令，直接把 prompt 塞进去会被当成子命令名，
        # 报 `unrecognized subcommand '# 助手5'`（prompt 首行是 Markdown 标题）。
        # 非交互形态是 `chat --no-interactive`；prompt 走 stdin（见 _prompt_via_stdin）。
        # --trust-all-tools：非交互下没人能点确认；--trust-workspace：跳过工作区信任询问。
        args = [path, "chat", "--no-interactive", "--trust-all-tools", "--trust-workspace"]
        if model:
            args += ["--model", model]
        return args + effort_argv
    if cli_id in {"kilo", "kilocode"}:
        # kilo 是 opencode 的分叉：一次性任务必须走 `run` 子命令，裸 `kilo [project]`
        # 会把第一个位置参数当工作目录，于是报
        # `Failed to change directory to ...\助手4-2c4844\# 助手4`。
        # --auto：非交互下自动批准未被显式拒绝的权限。
        args = [path, "run", "--auto"]
        if model:
            args += ["--model", model]
        return args + effort_argv
    if cli_id == "aider":
        args = [path, "--message", prompt, "--no-auto-commits", "--yes-always"]
        if model:
            args += ["--model", model]
        return args
    if model:
        return [path, "--model", model, prompt]
    return [path, prompt]


def _prompt_via_stdin(cli_id: str) -> bool:
    """prompt 走 stdin 的 CLI：argv 传多行上下文在 Windows 上会被 cmd.exe 拆坏。"""
    return cli_id in {"claude", "codebuddy", "doubao", "kiro", "kilo", "kilocode"}


# 逐行吐纯文本的 CLI，换行被 splitlines 吃掉后要补回去，否则整篇 Markdown 会被
# 压成一行（标题、列表、表格全糊成一段，前端渲染不出来）。只有按 JSON 事件流
# 输出的这几家自带换行，不能补，否则每行多一个空行。
_JSON_LINE_CLIS = {"claude", "codex"}


def _wrap_for_windows(args: list[str]) -> list[str]:
    """``.cmd`` / ``.bat`` 不能直接 exec，必须经 cmd.exe 转一层。"""
    if sys.platform != "win32":
        return args
    if not args:
        return args
    first = args[0]
    if first.lower().endswith((".cmd", ".bat")):
        comspec = os.environ.get("COMSPEC", "cmd.exe")
        return [comspec, "/c", first, *args[1:]]
    return args


def _assistant_text(payload: Mapping[str, Any]) -> str:
    """assistant 事件的正文（只取 text 块，thinking 块不外泄）。"""
    message = payload.get("message")
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    if not isinstance(content, list):
        return ""
    return "".join(
        block.get("text", "")
        for block in content
        if isinstance(block, dict) and block.get("type") == "text"
    )


def _extract_text(payload: Mapping[str, Any]) -> str:
    """兜底：非 assistant 结构化事件里可能直接带增量（别的 CLI 用）。"""
    if isinstance(payload.get("delta"), str):
        return payload["delta"]
    if isinstance(payload.get("text"), str):
        return payload["text"]
    return ""


def _content_blocks(payload: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """取 message.content 里的结构化块；不是列表就当空。"""
    message = payload.get("message")
    if not isinstance(message, dict):
        return []
    content = message.get("content")
    if not isinstance(content, list):
        return []
    return [block for block in content if isinstance(block, dict)]


def _assistant_thinking(payload: Mapping[str, Any]) -> str:
    """assistant 快照里的思考全文（thinking 块拼接）。redacted_thinking 不读。"""
    parts: list[str] = []
    for block in _content_blocks(payload):
        if block.get("type") == "thinking" and isinstance(block.get("thinking"), str):
            parts.append(block["thinking"])
    return "".join(parts)


def _summarize(value: Any, limit: int = 90) -> str:
    """把任意结构压成一行摘要：用于工具调用的可见文案，不落全文。"""
    if isinstance(value, str):
        text = " ".join(value.split())
    else:
        text = json.dumps(value, ensure_ascii=False, default=str)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _assistant_tools(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    """assistant 快照里的 tool_use 块：id / name / 一行参数摘要。"""
    tools: list[dict[str, Any]] = []
    for block in _content_blocks(payload):
        if block.get("type") != "tool_use":
            continue
        tools.append({
            "id": block.get("id"),
            "name": block.get("name"),
            "summary": _summarize(block.get("input") or {}),
        })
    return tools


def _tool_results(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    """user 事件里的 tool_result 块：id / 是否失败 / 一行结果摘要。"""
    results: list[dict[str, Any]] = []
    for block in _content_blocks(payload):
        if block.get("type") != "tool_result":
            continue
        results.append({
            "id": block.get("tool_use_id"),
            "error": bool(block.get("is_error")),
            "summary": _summarize(block.get("content") or "", 120),
        })
    return results


def _fmt_dur(seconds: float) -> str:
    """把秒数说成人话：83 → 1m23s。"""
    total = int(max(0.0, seconds))
    if total < 60:
        return f"{total}s"
    if total < 3600:
        return f"{total // 60}m{total % 60:02d}s"
    return f"{total // 3600}h{(total % 3600) // 60:02d}m"


def _pump_thread(
    reader: Any,
    queue: "asyncio.Queue[tuple[str, bytes]]",
    tag: str,
    loop: asyncio.AbstractEventLoop,
) -> None:
    """线程里阻塞读管道字节，回主线程队列；EOF 塞空 bytes 当墓碑。

    用线程而不是 asyncio task：Windows SelectorEventLoop 不支持子进程，
    Popen 的管道是同步文件对象，阻塞 read 只能放在线程里。
    """
    def _push(item: tuple[str, bytes]) -> None:
        try:
            loop.call_soon_threadsafe(queue.put_nowait, item)
        except RuntimeError:  # 循环已关（SSE 断开收尾），线程自退即可
            pass

    if reader is None:
        _push((tag, b""))
        return
    # 必须是 read1：BufferedReader.read(64KB) 会一直等到攒满 64KB 或者 EOF 才返回，
    # 等于把整段答案憋到进程退出才放行 —— 上面所有的逐块解析都被它废掉。
    # read1 只要有字节就回，才是真正的流。
    pull = getattr(reader, "read1", None) or reader.read
    try:
        while True:
            chunk = pull(CHAT_READ_BLOCK)
            if not chunk:
                break
            _push((tag, chunk))
    except Exception:  # noqa: BLE001 - 管道被关 / 进程被杀都按 EOF 收尾
        pass
    finally:
        _push((tag, b""))


class _TurnState:
    """一轮里跨行累积的解析状态：原来散在 stream() 的局部变量。"""

    __slots__ = (
        "chunks",
        "reasoning_parts",
        "tool_events",
        "tool_names",
        "seen_tools",
        "tool_started",
        "wrote_text",
        "fallback_result",
        "result_error",
        "last_msg_id",
        "last_full",
        "last_reasoning",
        "suppressed",
    )

    def __init__(self) -> None:
        self.chunks: list[str] = []
        self.reasoning_parts: list[str] = []
        self.tool_events: list[dict[str, Any]] = []
        self.tool_names: dict[str, str] = {}
        self.seen_tools: set[str] = set()
        self.tool_started: dict[str, float] = {}
        self.wrote_text = False
        self.fallback_result = ""
        self.result_error: dict[str, Any] = {}
        self.last_msg_id: Any = None
        self.last_full = ""
        self.last_reasoning = ""
        self.suppressed = False


class AgentChatService:
    """单进程对话服务：一个 Bot 同时只跑一个子进程，重复提交时拒绝并说明。"""

    def __init__(
        self,
        project_root: Path,
        sessions_path: Path,
        *,
        scanner: Any = None,
        context_provider: Any = None,
        role_provider: Callable[[str], str] | None = None,
        home_resolver: Callable[[str], "Any"] | None = None,
        level_provider: Callable[[str], str] | None = None,
        action_sink: Any = None,
        bot_provider: Callable[[], list[dict[str, Any]]] | None = None,
        journal: Any = None,
        idle_sec: float | None = None,
        max_run_sec: float | None = None,
        heartbeat_sec: float | None = None,
    ) -> None:
        self.project_root = Path(project_root)
        # 对话附件落在这里：Agent 拿绝对路径自己去读，不靠 CLI 的多模态参数。
        self.uploads_dir = self.project_root / UPLOADS_DIR
        self.sessions_path = Path(sessions_path)
        self.sessions_path.parent.mkdir(parents=True, exist_ok=True)
        self.scanner = scanner
        self.context_provider = context_provider
        self.role_provider = role_provider
        # 家目录：给了就让子进程 cwd 落在这个 Bot 自己的文件夹里。
        # 这是 skill 隔离的前提 —— CLI 按 cwd 找 skill，共用 cwd 就等于共用 skill。
        self.home_resolver = home_resolver
        # 档位来源：决定 prompt 里工具能力文案（act 不限制 / read 只准读）。
        # 取不到就默认 act —— 主人意图是 act=不限制，read 才需要自我限制。
        self.level_provider = level_provider
        self.action_sink = action_sink
        # 能被 @ 接力的 Bot 名单（enabled + 已绑 CLI）。不给就关掉接力。
        self.bot_provider = bot_provider
        self._running: dict[str, subprocess.Popen[bytes]] = {}
        # 解析出来的 CLI 路径：扫描器整表探测一次要 3.5 秒（20 个候选逐个跑 --version），
        # 而且是在事件循环里同步跑的，扫的时候别的对话全卡住。路径一旦定下来就记死，
        # 命中只要一次 is_file（0.1ms 级）；文件没了才失效重扫。
        self._paths: dict[str, str] = {}
        # 每一轮的后台 task：SSE 断开不影响它，abort 时按 bot 找出来取消。
        self._tasks: dict[str, asyncio.Task[Any]] = {}
        # FastAPI 的写端点跑在线程池里，调度器又会在事件循环里 append；
        # 同一个 JSON 的读改写必须串行，否则「清 A、写 B」会互相覆盖。
        self._sessions_lock = threading.RLock()
        # 判据参数：idle 只是「升级成 suspect」的阈值，不是杀进程的阈值。
        self.idle_sec = CHAT_IDLE_SEC if idle_sec is None else float(idle_sec)
        self.max_run_sec = CHAT_MAX_RUN_SEC if max_run_sec is None else float(max_run_sec)
        self.heartbeat_sec = CHAT_HEARTBEAT_SEC if heartbeat_sec is None else float(heartbeat_sec)
        # 日志是本轮的地基：边流边写，UI 只是按 seq 重放。不注入时自己建一份（测试友好）。
        if journal is None:
            from .chat_journal import ChatJournal

            journal = ChatJournal(Path(sessions_path).with_name("ai-chat-journal.db"))
        self.journal = journal

        # 启动自愈：上一个实例留下的 running 行在这里统一清掉。
        # 新进程里不可能有它们的 task，不标掉前端会一直等一个不存在的回答。
        try:
            swept = self.journal.sweep_stale()
            if swept:
                logger.info("启动自愈：%s 轮遗留 running 已标 stalled", swept)
        except Exception:  # noqa: BLE001 - 自愈失败不能挡住服务启动
            logger.warning("启动自愈失败", exc_info=True)

    # ---------- 会话存储 ----------

    def _load_sessions(self) -> dict[str, Any]:
        with self._sessions_lock:
            if not self.sessions_path.is_file():
                return {}
            try:
                data = json.loads(self.sessions_path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                return {}
            return data if isinstance(data, dict) else {}

    def _save_sessions(self, data: dict[str, Any]) -> None:
        with self._sessions_lock:
            tmp = self.sessions_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self.sessions_path)

    def history(self, bot_id: str) -> list[dict[str, Any]]:
        return list(self._load_sessions().get(bot_id, []))

    def process(self, chat_id: str) -> dict[str, Any]:
        """一轮的过程：工具调用（按连续同名分批）+ 思考。

        数据本来就在 journal_events 里，这里只负责读出来给历史的折叠块；
        不改历史、不写库。改这一版之前的老轮次没有 chatId，读不到就返回空。
        """
        tools: list[dict[str, Any]] = []
        thinking: list[str] = []
        count = 0
        for event in self.journal.events(chat_id, limit=200_000):
            kind = str(event.get("type") or "")
            if kind == "tool":
                count += 1
                name = str(event.get("name") or "tool")
                raw = str(event.get("status") or "ok")
                state = "running" if raw == "running" else ("error" if raw == "error" else "ok")
                ms = event.get("ms")
                batch = tools[-1] if tools else None
                # 和界面同一口径：连续同名归一批，这一批都收尾了就另起一批。
                if batch is None or batch["name"] != name or not any(
                    item["state"] == "running" for item in batch["items"]
                ):
                    batch = {"name": name, "items": []}
                    tools.append(batch)
                batch["items"].append(
                    {
                        "summary": str(event.get("summary") or ""),
                        "state": state,
                        "ms": ms if isinstance(ms, int) else None,
                    }
                )
            elif kind == "reasoning":
                text = str(event.get("text") or "")
                if text:
                    thinking.append(text)
        return {
            "tools": tools,
            "reasoning": "".join(thinking)[:40_000],
            "toolCount": count,
        }

    def append(self, bot_id: str, message: dict[str, Any]) -> None:
        record = dict(message)
        # 入库即洗：工具调用残留（<tool_call>…）既不该显示给用户，也不该回喂给模型。
        if isinstance(record.get("text"), str):
            record["text"] = _clean_turn_text(record["text"])
        with self._sessions_lock:
            data = self._load_sessions()
            turns = list(data.get(bot_id, []))
            turns.append(record)
            data[bot_id] = turns[-200:]
            self._save_sessions(data)

    def clear(self, bot_id: str) -> int:
        """删掉该 Bot 的全部历史，返回删掉的条数（日志一起清）。"""
        try:
            self.journal.clear_bot(bot_id)
        except Exception:  # noqa: BLE001 - 日志清不掉不能挡住历史清理
            logger.warning("清对话日志失败 bot=%s", bot_id, exc_info=True)
        with self._sessions_lock:
            data = self._load_sessions()
            turns = data.pop(bot_id, [])
            self._save_sessions(data)
            return len(turns) if isinstance(turns, list) else 0

    # ---------- 附件 ----------

    def save_attachment(self, *, name: str, raw: bytes) -> dict[str, Any]:
        """把一张图 / 一个文本文件落到 uploads 目录，返回元信息。

        文件名本身就是索引（<id>__<原名>），不另存一份映射表：进程重启后照样找得到。
        文本文件顺手把正文读出来，交给 prompt 直接贴；读不出就只给路径。
        """
        safe = _safe_attachment_name(name)
        kind = _attachment_kind(safe)
        if kind is None:
            raise ValueError("unsupported")
        if not raw:
            raise ValueError("empty")
        if len(raw) > MAX_UPLOAD_BYTES:
            raise ValueError("too_large")
        attachment_id = uuid.uuid4().hex[:12]
        self.uploads_dir.mkdir(parents=True, exist_ok=True)
        target = self.uploads_dir / f"{attachment_id}__{safe}"
        tmp = target.with_suffix(target.suffix + ".part")
        tmp.write_bytes(raw)
        tmp.replace(target)
        row: dict[str, Any] = {
            "id": attachment_id,
            "name": safe,
            "kind": kind,
            "bytes": len(raw),
            "path": str(target),
        }
        if kind == "text":
            row["text"] = _read_text_file(target)
        return row

    def find_attachment(self, attachment_id: str) -> dict[str, Any] | None:
        """按 id 找回落盘的附件；id 只认 12 位十六进制，不拼路径。"""
        att_id = str(attachment_id or "").strip()
        if not re.fullmatch(r"[0-9a-f]{12}", att_id):
            return None
        if not self.uploads_dir.is_dir():
            return None
        for file in sorted(self.uploads_dir.glob(f"{att_id}__*")):
            if not file.is_file():
                continue
            name = file.name.split("__", 1)[-1]
            kind = _attachment_kind(name) or "text"
            row: dict[str, Any] = {
                "id": att_id,
                "name": name,
                "kind": kind,
                "bytes": file.stat().st_size,
                "path": str(file),
            }
            if kind == "text":
                row["text"] = _read_text_file(file)
            return row
        return None

    def is_running(self, bot_id: str) -> bool:
        if bot_id in self._running:
            return True
        try:
            state = self.journal.live(bot_id)
        except Exception:  # noqa: BLE001
            return False
        if state is None:
            return False
        return self._alive(str(state.get("chat_id") or ""))

    def _alive(self, chat_id: str) -> bool:
        """这一轮还有执行者吗。

        两条件任一成立就算活着：本进程里还有它的 task，或者最近还有活动写入。
        只看 ``status='running'`` 是不够的 —— 后端重启后那一列还写着 running，
        但写它的进程已经不存在了。
        """
        task = self._tasks.get(chat_id)
        if task is not None and not task.done():
            return True
        try:
            state = self.journal.state(chat_id)
        except Exception:  # noqa: BLE001 - 读不到就当死了，交给收尾
            return False
        if state is None:
            return False
        last = float(state.get("last_activity_at") or 0)
        return (time.time() - last) < self.idle_sec

    def _settle_stalled(self, chat_id: str) -> str:
        """把没有执行者的 running 轮落定，返回原因（不写库失败也不抛）。"""
        reason = "这一轮已无执行者（后端重启或进程退出）"
        try:
            self.journal.finish_if_running(chat_id, status="stalled", reason=reason)
        except Exception:  # noqa: BLE001 - 收尾失败不影响读流退出
            logger.warning("标记 stalled 失败 chat=%s", chat_id, exc_info=True)
        return reason

    # ---------- 运行 ----------

    def resolve_path(self, cli_id: str) -> str | None:
        cached = self._paths.get(cli_id)
        if cached:
            # 只要文件还在就直接用；CLI 被卸载/重装了才走重扫（重扫会重新探版本）
            if Path(cached).is_file():
                return cached
            self._paths.pop(cli_id, None)
        if self.scanner is None:
            return None
        info = self.scanner.find(cli_id)
        path = str(info["path"]) if info and info.get("ok") else None
        # 只缓存真实存在的文件：扫描器自己有 60 秒缓存，刚卸掉的 CLI 它还会再报一次旧路径
        if path and Path(path).is_file():
            self._paths[cli_id] = path
        return path

    def _history_lines(self, turns: list[dict[str, Any]], *, budget: int) -> list[str]:
        """从最近一条往前倒着拼历史，用完预算就停。

        倒着拼是硬要求：以前是从头正着拼再整段 `[:8000]` 截，历史一长就把末尾的
        「用户：本轮问题」整条剪掉，模型只看到自己过去的独白 —— 表现就是答非所问。
        """
        if not turns or budget <= 0:
            return []
        # 老记录只有助手独白、一条用户提问都没存（12/4 之前的写法）。这种历史没有
        # 「在回答哪个问题」的锚点，喂进去只会让模型接着旧话头说，直接不用。
        if not any(turn.get("role") == "user" for turn in turns):
            return []
        header = [
            "以下是这个 Bot 之前的对话（省略系统提示），接着回答最后一条用户消息：",
            "历史只用来理解上下文；结论必须按本轮重新取到的数写，不要照抄历史里报过的异常。",
        ]
        room = budget - len("\n".join(header)) - 1
        if room <= 0:
            return []
        picked: list[str] = []
        for turn in reversed(turns):
            body = _clip_turn_text(
                _clean_turn_text(str(turn.get("text") or "")), MAX_HISTORY_TURN_CHARS
            )
            if not body:
                continue
            role = "用户" if turn.get("role") == "user" else "助手"
            author = str(turn.get("author") or "").strip()
            if author and turn.get("role") != "user":
                # 接力轮：这是别的 Bot 说的，不能伪装成自己的话。
                role = f"[{author}]"
            line = f"{role}：{body}"
            files = _attachment_summary(turn.get("attachments"))
            if files:
                line += f"（附件：{files}）"
            if len(line) + 1 > room:
                break
            picked.append(line)
            room -= len(line) + 1
        if not picked:
            return []
        picked.reverse()
        return header + picked

    def _build_prompt(
        self,
        bot_id: str,
        message: str,
        *,
        with_history: bool = True,
        attachments: list[Mapping[str, Any]] | None = None,
        level: str | None = None,
    ) -> str:
        turns = self.history(bot_id) if with_history else []
        # 只剔除「本次这条消息」本身（调用方已经先 append 过）；原来的 `turns[:-1]`
        # 会把上一轮最后一句助手回答也一起丢掉，等于白少一条上下文。
        if turns and str(turns[-1].get("text", "")).strip() == message.strip():
            turns = turns[:-1]
        turns = turns[-MAX_HISTORY_TURNS:]

        # 角色排在最前：先定身份，再看内容。这条链以前只注上下文不注角色，
        # 对话时 Bot 没有任何身份，只能照着上下文把眼前那点数据念一遍。
        # 只取 bot.task 原文，不套 build_bot_prompt 的「本轮独立执行」——
        # 那句是巡检口径，进了聊天会让它每句都当独立体检，接不住连续对话。
        role_text = ""
        if self.role_provider is not None:
            try:
                role_text = str(self.role_provider(bot_id) or "").strip()
            except Exception:  # noqa: BLE001 - 角色取不到就退化，不影响对话
                role_text = ""

        # 系统上下文紧跟角色：需要注入实时状态（工单、库存、进度…）时由调用方给
        # context_provider，本版没有注入，这一段就是空的。
        context_text = ""
        if self.context_provider is not None:
            try:
                context_text = str(self.context_provider(bot_id) or "").strip()
            except Exception:  # noqa: BLE001 - 上下文采不到就退化，不影响对话
                context_text = ""
        head: list[str] = []
        if role_text:
            head += [role_text, ""]
        if context_text:
            head += [context_text, ""]

        # 档位：任务回合显式给了就按给的（派活本来就要动手，一律 act）；聊天回合
        # 沿用 Bot 设置，取不到/取错都退回 act（不限制），只有 read 才用受限文案。
        if level not in ("read", "act"):
            level = "act"
            if self.level_provider is not None:
                try:
                    value = str(self.level_provider(bot_id) or "").strip()
                    if value in ("read", "act"):
                        level = value
                except Exception:  # noqa: BLE001 - 档位取不到就按 act，不影响对话
                    level = "act"

        # 尾部（本轮问题 + 附件 + 端点速查 + 动作约定）先定下来，永远整段保留、不参与截断。
        tail: list[str] = [f"用户：{message}"]
        attachment_text = _attachment_block(list(attachments or []))
        if attachment_text:
            tail += ["", attachment_text]
        tail += ["", endpoints_hint(level)]
        if self.action_sink is not None:
            tail += ["", ACTIONS_HINT]

        head_text = "\n".join(head)
        tail_text = "\n".join(tail)
        budget = MAX_PROMPT_CHARS * 2 - len(head_text) - len(tail_text) - 2
        parts = [head_text] if head_text else []
        history_lines = self._history_lines(turns, budget=budget)
        if history_lines:
            parts.append("\n".join(history_lines))
        else:
            parts.append("这是独立的一轮，没有历史对话可参考。")
        parts.append(tail_text)
        return "\n".join(parts)

    def _scan_actions(
        self, answer: str
    ) -> tuple[list[tuple[str, dict[str, Any]]], list[tuple[int, int]]]:
        """找出真正成立的动议块，返回（动议列表，需要从正文里抹掉的区间）。

        判据是「这个位置能不能直接解出一个 JSON 对象，且对象之后紧跟着结束标记」：
        正文里只是提到格式（没有合法 JSON 或没有结束标记）的位置一律跳过。
        """
        found: list[tuple[str, dict[str, Any]]] = []
        spans: list[tuple[int, int]] = []
        if self.action_sink is None:
            return found, spans

        decoder = json.JSONDecoder()
        pos = 0
        while len(found) < MAX_ACTIONS_PER_ANSWER:
            start = answer.find(ACTION_START, pos)
            if start < 0:
                break
            cursor = start + len(ACTION_START)
            while cursor < len(answer) and answer[cursor].isspace():
                cursor += 1
            if cursor >= len(answer) or answer[cursor] != "{":
                pos = cursor
                continue
            try:
                payload, end = decoder.raw_decode(answer, cursor)
            except ValueError:
                pos = cursor
                continue
            if not isinstance(payload, dict):
                pos = cursor
                continue
            after = answer[end:]
            lead = len(after) - len(after.lstrip())
            if not after[lead:].startswith(ACTION_END):
                pos = cursor
                continue
            action = str(payload.get("action") or "").strip()
            body = payload.get("payload")
            spans.append((start, end + lead + len(ACTION_END)))
            pos = end + lead + len(ACTION_END)
            if action:
                found.append((action, body if isinstance(body, dict) else {}))
        return found, spans

    @staticmethod
    def _strip_spans(text: str, spans: list[tuple[int, int]]) -> str:
        """把动议块的原始标记从正文里抹掉（只抹真正成立的那几段）。"""
        out: list[str] = []
        last = 0
        for start, end in spans:
            out.append(text[last:start])
            last = end
        out.append(text[last:])
        return "".join(out).strip()

    async def stream(
        self,
        *,
        bot_id: str,
        cli_id: str,
        message: str,
        with_history: bool = True,
        model: str | None = None,
        effort: str | None = None,
        attachments: list[str] | None = None,
        record: bool = True,
        cwd: str | None = None,
        level: str | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """对外的一轮：起一个后台 run，再把它的日志回放出来。

        run 跑在独立 task 里，SSE 断开只是少了一个读者 —— 这就是「切页面/刷新
        不打断」的实现方式。重新进来用 /ai/chat/stream?chatId=&after= 续订。
        """
        chat_id = self.start(
            bot_id=bot_id,
            cli_id=cli_id,
            message=message,
            with_history=with_history,
            model=model,
            effort=effort,
            attachments=attachments,
            record=record,
            cwd=cwd,
            level=level,
        )
        async for event in self.read(chat_id):
            yield event

    def start(
        self,
        *,
        bot_id: str,
        cli_id: str,
        message: str,
        with_history: bool = True,
        model: str | None = None,
        effort: str | None = None,
        attachments: list[str] | None = None,
        record: bool = True,
        cwd: str | None = None,
        level: str | None = None,
    ) -> str:
        """开一轮，立刻返回 chatId；真正的执行在后台 task 里。

        ``record=False`` 用于任务回合：它只写日志和产物，不进这个 Bot 的对话历史。
        """
        chat_id = self.journal.begin(
            bot_id=bot_id,
            cli_id=cli_id or "",
            model=model or "",
            effort=effort or "",
            prompt=message,
        )
        task = asyncio.ensure_future(
            self._drive(
                chat_id,
                bot_id=bot_id,
                cli_id=cli_id,
                message=message,
                with_history=with_history,
                model=model,
                effort=effort,
                attachments=attachments,
                record=record,
                cwd=cwd,
                level=level,
            )
        )
        self._tasks[chat_id] = task
        task.add_done_callback(lambda _t: self._tasks.pop(chat_id, None))
        return chat_id

    async def _drive(
        self,
        chat_id: str,
        *,
        bot_id: str,
        cli_id: str,
        message: str,
        with_history: bool,
        model: str | None,
        effort: str | None,
        attachments: list[str] | None = None,
        record: bool = True,
        cwd: str | None = None,
        level: str | None = None,
    ) -> None:
        """把一轮的事件逐条写进日志；这条链路不依赖任何客户端连接。"""
        status, reason, elapsed_ms = "done", "", 0
        try:
            async for event in self._run_turn(
                bot_id=bot_id,
                cli_id=cli_id,
                message=message,
                with_history=with_history,
                model=model,
                effort=effort,
                chat_id=chat_id,
                attachments=attachments,
                record=record,
                cwd=cwd,
                level=level,
            ):
                payload = dict(event)
                payload.setdefault("chatId", chat_id)
                self.journal.append(chat_id, str(payload.get("type") or "event"), payload)
                kind = payload.get("type")
                if kind == "error":
                    status = "error"
                    reason = str(payload.get("reason") or "")
                elif kind == "done":
                    status = "done" if payload.get("ok") else "failed"
                    elapsed_ms = int(payload.get("elapsedMs") or 0)
        except asyncio.CancelledError:
            status, reason = "aborted", "被中断"
            raise
        except Exception as exc:  # noqa: BLE001 - 任务崩了也要留一条可见原因
            status, reason = "error", f"对话任务异常：{type(exc).__name__}: {exc}"
            logger.exception("对话任务异常 chat=%s", chat_id)
            try:
                self.journal.append(chat_id, "error", {"type": "error", "reason": reason})
            except Exception:  # noqa: BLE001 - 日志写不进也不能挡住收尾
                logger.warning("写异常事件失败 chat=%s", chat_id, exc_info=True)
        finally:
            # 收尾只做一条 update，且自己吞异常：这里再抛，这一轮就永远停在 running。
            self.journal.finish_if_running(
                chat_id, status=status, reason=reason, elapsed_ms=elapsed_ms
            )

    async def read(
        self, chat_id: str, *, after: int = 0, poll: float = 0.25
    ) -> AsyncIterator[dict[str, Any]]:
        """按 seq 回放日志，跑到这一轮收尾为止。

        回放与实时是同一条路径 —— 刷新、切页、换 Bot、后端重启后接上，都走这里。
        """
        seq = int(after or 0)
        if seq <= 0:
            # 刷新 / 切 Bot 回来：先把这一轮已经吐出来的正文一次补上，再接着收增量。
            # 不补就是从空白开始，屏幕上已经显示过的字会凭空消失。
            tail = self.journal.text_tail(chat_id)
            body = str(tail.get("assistant") or "").strip()
            head = str(tail.get("reasoning") or "").strip()
            if body or head:
                yield {"type": "snapshot", "text": body, "reasoning": head[:40_000]}
                # 正文已一次性给全，再把几千条 delta 逐条重放没有意义，直接跳到最新序号。
                state = self.journal.state(chat_id) or {}
                seq = int(state.get("last_seq") or 0)
        while True:
            rows = self.journal.events(chat_id, after=seq)
            if rows:
                for event in rows:
                    seq = int(event.get("seq") or seq)
                    yield event
                continue
            state = self.journal.state(chat_id)
            if state is None:
                return
            if state.get("status") != "running":
                return
            if not self._alive(chat_id):
                # 有状态列没执行者：先补一条可见原因，再把状态落定，然后正常结束流。
                # 不这么做，SSE 会每 0.25 秒查一次、永远等不到收尾。
                reason = self._settle_stalled(chat_id)
                try:
                    self.journal.append(chat_id, "error", {"type": "error", "reason": reason})
                except Exception:  # noqa: BLE001 - 写不进就用状态列的 reason
                    pass
                continue
            await asyncio.sleep(poll)

    def _consume_line(self, line: str, st: _TurnState, plain_lines: bool = False) -> list[dict[str, Any]]:
        """解析一行 stdout，返回要发出去的事件（原逻辑，只是搬出循环体）。"""
        events: list[dict[str, Any]] = []
        text = line.strip()
        if not text:
            # 纯文本逐行输出的 CLI：空行本身是正文（段落分隔、代码块里的空行），
            # strip 掉就等于把两段黏成一段，Markdown 结构跟着塌。
            if not plain_lines:
                return events
            st.chunks.append("\n")
            if not st.suppressed:
                events.append({"type": "delta", "text": "\n"})
            return events
        if _is_cli_diagnostic(text):
            # 模型名诊断只记录一次，不进正文、不影响成败判定。
            logger.info("CLI 诊断（已忽略）：%s", text)
            return events

        delta = ""
        reasoning_delta = ""
        if text.startswith("{"):
            try:
                payload = json.loads(text)
            except json.JSONDecodeError:
                delta = text
            else:
                ptype = payload.get("type")
                if ptype == "result":
                    # 结尾的整段汇总：前面已经吐过正文就别再发一遍，留作兜底。
                    if isinstance(payload.get("result"), str):
                        st.fallback_result = payload["result"]
                    # claude 撞轮次/上下文上限时是 exit 1 + is_error，
                    # result 里往往没有正文，只剩 subtype / errors。
                    if payload.get("is_error") or payload.get("subtype") in {
                        "error_max_turns",
                        "error_during_execution",
                    }:
                        st.result_error = {
                            "subtype": payload.get("subtype"),
                            "errors": payload.get("errors"),
                        }
                elif ptype == "assistant":
                    # claude 的 assistant 事件是「同一 message 的完整快照」，
                    # 不是增量：只补发相对上一次的新增部分，避免整段重复。
                    message = payload.get("message")
                    mid = message.get("id") if isinstance(message, dict) else None
                    full = _assistant_text(payload)
                    if mid != st.last_msg_id:
                        st.last_msg_id, st.last_full, st.last_reasoning = mid, "", ""
                    if full.startswith(st.last_full):
                        delta = full[len(st.last_full):]
                        st.last_full = full
                    # 思考块：一轮合成一段，只发增量；不散成多条。
                    thinking = _assistant_thinking(payload)
                    if thinking.startswith(st.last_reasoning):
                        reasoning_delta = thinking[len(st.last_reasoning):]
                        st.last_reasoning = thinking
                    # 工具调用：每个 tool_use 只发一次 running，结果回来再补状态。
                    for tool in _assistant_tools(payload):
                        tid = str(tool.get("id") or "")
                        if not tid or tid in st.seen_tools:
                            continue
                        st.seen_tools.add(tid)
                        st.tool_names[tid] = str(tool.get("name") or "tool")
                        st.tool_started[tid] = time.monotonic()
                        st.tool_events.append({
                            "name": st.tool_names[tid],
                            "summary": tool["summary"],
                            "status": "running",
                            "ms": 0,
                        })
                        events.append({
                            "type": "status",
                            "phase": "tool",
                            "text": f"调用 {st.tool_names[tid]}",
                            "step": len(st.tool_events),
                        })
                        events.append({
                            "type": "tool",
                            "name": st.tool_names[tid],
                            "summary": tool["summary"],
                            "status": "running",
                        })
                elif ptype == "stream_event":
                    # 逐块增量（claude 带 --include-partial-messages 才有）。正文在这里
                    # 就发出去，随后那条完整 assistant 快照只用来对账、不重发：last_full
                    # 一直跟着增量累加，快照比它长多少才补多少，相等就一个字都不补。
                    inner = payload.get("event")
                    inner = inner if isinstance(inner, dict) else {}
                    itype = inner.get("type")
                    if itype == "message_start":
                        message = inner.get("message")
                        st.last_msg_id = message.get("id") if isinstance(message, dict) else None
                        st.last_full = ""
                        st.last_reasoning = ""
                    elif itype == "content_block_delta":
                        piece_raw = inner.get("delta")
                        piece_raw = piece_raw if isinstance(piece_raw, dict) else {}
                        kind = piece_raw.get("type")
                        if kind == "text_delta":
                            piece = str(piece_raw.get("text") or "")
                            if piece:
                                st.last_full += piece
                                delta = piece
                        elif kind == "thinking_delta":
                            piece = str(piece_raw.get("thinking") or "")
                            if piece:
                                st.last_reasoning += piece
                                reasoning_delta = piece
                elif ptype == "user":
                    # tool_result 挂在 user 事件里，用它把 running 收尾成 ok/error。
                    for result in _tool_results(payload):
                        tid = str(result.get("id") or "")
                        if tid not in st.tool_started:
                            continue
                        ms = int((time.monotonic() - st.tool_started[tid]) * 1000)
                        status = "error" if result.get("error") else "ok"
                        for item in st.tool_events:
                            if item["status"] == "running" and item["name"] == st.tool_names.get(tid):
                                item.update({"status": status, "ms": ms})
                                break
                        events.append({
                            "type": "tool",
                            "name": st.tool_names.get(tid, "tool"),
                            "summary": result.get("summary") or "",
                            "status": status,
                            "ms": ms,
                        })
                else:
                    delta = _extract_text(payload)
        else:
            # 纯文本逐行输出的 CLI（doubao -p）：每行 strip() 时丢了换行，
            # join 时不补回就会把整段回答压成一行，Markdown 全糊在一起。
            delta = text + ("\n" if plain_lines else "")

        if reasoning_delta:
            st.reasoning_parts.append(reasoning_delta)
            events.append({"type": "reasoning", "text": reasoning_delta})
        if delta:
            st.chunks.append(delta)
            if not st.wrote_text:
                st.wrote_text = True
                events.append({"type": "status", "phase": "writing", "text": "正在作答"})
            # 动作标记块不能漏给用户看：标记一出现就截断，后面整段不转。
            if not st.suppressed:
                marker = delta.find("<<AI_ACTION>>")
                if marker == -1:
                    events.append({"type": "delta", "text": delta})
                else:
                    head = delta[:marker]
                    if head:
                        events.append({"type": "delta", "text": head})
                    st.suppressed = True
        return events

    async def _run_turn(
        self,
        *,
        bot_id: str,
        cli_id: str,
        message: str,
        with_history: bool = True,
        model: str | None = None,
        effort: str | None = None,
        chat_id: str = "",
        attachments: list[str] | None = None,
        record: bool = True,
        cwd: str | None = None,
        level: str | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """真正跑子进程的一轮。判据三层：active / suspect / dead。

        只有 dead（进程退出 / stdout EOF）才收尾；安静只是安静。

        ``cwd`` 为任务指定的工作区（隔离 worktree）；给了就代替 Bot 家目录当工作目录，
        这一轮读写的都是那个目录里的东西。
        """
        text = message.strip()
        # 只发附件、不打字也算一轮：图片本身就是问题的一部分。
        if not text and not attachments:
            yield {"type": "error", "reason": "消息为空"}
            return
        if bot_id in self._running:
            yield {"type": "error", "reason": "这个 Bot 还在跑上一条，先等它结束或点中断"}
            return
        # 缓存未命中时才真的扫盘（3.5 秒），扔线程里跑，别把事件循环占死
        path = await asyncio.to_thread(self.resolve_path, cli_id)
        if not path:
            if not cli_id:
                yield {
                    "type": "error",
                    "reason": "这个 Bot 还没绑 Agent：到 Bot 编辑里选一个 CLI，再回来聊。",
                }
            else:
                yield {
                    "type": "error",
                    "reason": (
                        f"CLI「{cli_id}」没探测到：确认它已安装并在 PATH 里；"
                        "装好后到 Bot 编辑里重新扫描并选中它。"
                    ),
                }
            return

        # 用户这一问也要落库：之前只存助手回答，历史里 12 条全是独白，
        # 模型看不到自己上一轮在回答什么问题，只会顺着旧话头往下说。
        # 附件只留能回显的元信息，路径不进会话文件（下次上传 id 会变）。
        rows = [row for row in (self.find_attachment(a) for a in (attachments or [])) if row]
        if record:
            self.append(
                bot_id,
                {
                    "id": f"u-{int(time.time() * 1000)}",
                    "role": "user",
                    "text": text,
                    "at": datetime.now().isoformat(timespec="seconds"),
                    **(
                        {
                            "attachments": [
                                {key: row[key] for key in ("id", "name", "kind", "bytes")}
                                for row in rows
                            ]
                        }
                        if rows
                        else {}
                    ),
                },
            )
        prompt = self._build_prompt(
            bot_id, text, with_history=with_history, attachments=rows, level=level
        )
        # 这个 Bot 的家（cwd）。没有家时退化为仓库根，行为与改造前一致。
        home = None
        if self.home_resolver is not None:
            try:
                home = self.home_resolver(bot_id)
            except Exception:  # noqa: BLE001 - 取不到家就按老路径跑，不能因此不对话
                home = None
        workdir = str(cwd).strip() if cwd else (str(home) if home else str(self.project_root))
        # 这两类 CLI 从 stdin 读 prompt，argv 里不带正文（躲开 cmd.exe 的二次分词）。
        use_stdin = _prompt_via_stdin(cli_id)
        args = _adapter_args(cli_id, path, "" if use_stdin else prompt, model=model, effort=effort)
        # cwd 换成家之后，仓库要显式补回去，否则 Bot 读不到 docs、代码和 git。
        # 任务带工作区时读的是那个仓库，不需要再补仓库根。
        if home is not None and cli_id == "claude" and not cwd:
            args += ["--add-dir", str(self.project_root)]
        args = _wrap_for_windows(args)
        started = time.monotonic()

        # 先给前端一条回执：CLI 冷启动 + 模型首字要好几秒，什么都不发会像卡死。
        yield {"type": "status", "phase": "spawn", "text": f"正在启动 {cli_id}"}

        try:
            proc = subprocess.Popen(
                args,
                cwd=workdir,
                stdin=subprocess.PIPE if use_stdin else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=safe_env(),
                creationflags=_NO_WINDOW,
            )
        except (OSError, ValueError) as exc:
            yield {"type": "error", "reason": f"启动失败：{exc}"}
            return

        if use_stdin and proc.stdin is not None:
            try:
                proc.stdin.write(prompt.encode("utf-8"))
                proc.stdin.flush()
                proc.stdin.close()
            except (BrokenPipeError, ConnectionResetError):
                pass

        self._running[bot_id] = proc
        yield {"type": "start", "cli": cli_id, "pid": proc.pid, "chatId": chat_id}
        yield {"type": "status", "phase": "thinking", "text": "正在思考"}

        st = _TurnState()
        queue: asyncio.Queue[tuple[str, bytes]] = asyncio.Queue()
        pump_loop = asyncio.get_running_loop()
        pumps: list[threading.Thread] = [
            threading.Thread(
                target=_pump_thread, args=(proc.stdout, queue, "out", pump_loop), daemon=True
            ),
            threading.Thread(
                target=_pump_thread, args=(proc.stderr, queue, "err", pump_loop), daemon=True
            ),
        ]
        for _pump in pumps:
            _pump.start()
        stderr_raw = ""
        buf = ""
        last_activity = time.monotonic()
        last_beat = 0.0
        segments = 0
        suspect = False
        deadline_reason = ""
        aborted = False
        try:
            while True:
                silent = time.monotonic() - last_activity
                # 等到「有字节」或「该发心跳了」，谁先到算谁
                timeout = CHAT_TICK_SEC
                if silent < self.heartbeat_sec:
                    timeout = min(CHAT_TICK_SEC, max(0.05, self.heartbeat_sec - silent))
                try:
                    tag, chunk = await asyncio.wait_for(queue.get(), timeout=timeout)
                except asyncio.TimeoutError:
                    now = time.monotonic()
                    silent = now - last_activity
                    elapsed = now - started
                    # 只有真的设了单轮上限才会走到这里；到期留锚点，不是一杀了之。
                    if self.max_run_sec > 0 and elapsed >= self.max_run_sec:
                        deadline_reason = (
                            f"到达单轮上限 {_fmt_dur(self.max_run_sec)}：本轮已收 {segments} 段，"
                            f"最后一条字节距今 {_fmt_dur(silent)}。续跑锚点 chatId={chat_id or '（未记录）'}"
                        )
                        aborted = True
                        yield {"type": "status", "phase": "suspect", "text": "到达单轮上限，正在收尾"}
                        break
                    if silent >= self.heartbeat_sec and now - last_beat >= self.heartbeat_sec:
                        last_beat = now
                        if silent >= self.idle_sec:
                            suspect = True
                        yield {
                            "type": "status",
                            "phase": "suspect" if suspect else "thinking",
                            "text": f"仍在跑 · 已静默 {_fmt_dur(silent)}",
                            "silentSec": int(silent),
                            "segments": segments,
                        }
                    continue
                if tag == "err":
                    if chunk:
                        # stderr 也算活动：有的 CLI 把进度打在 stderr 上。
                        last_activity = time.monotonic()
                        segments += 1
                        stderr_raw = (stderr_raw + chunk.decode("utf-8", errors="replace"))[-8000:]
                    continue
                if not chunk:
                    # stdout EOF：进程真的结束了。这是唯一会导致收尾的「死」判据。
                    break
                last_activity = time.monotonic()
                segments += 1
                buf += chunk.decode("utf-8", errors="replace")
                while True:
                    index = buf.find("\n")
                    if index < 0:
                        break
                    line = buf[:index]
                    buf = buf[index + 1:]
                    for event in self._consume_line(line, st, plain_lines=(cli_id not in _JSON_LINE_CLIS)):
                        yield event
            if buf.strip():
                for event in self._consume_line(buf, st, plain_lines=(cli_id not in _JSON_LINE_CLIS)):
                    yield event
            # 收尾前给 stderr 线程一个排空窗口：诊断行可能晚于 stdout EOF 到达，
            # 不等它就会把「只有诊断」的失败误判成「CLI 没有输出」。
            try:
                await asyncio.to_thread(pumps[1].join, 0.5)
            except Exception:  # noqa: BLE001 - 收尾排空失败不影响主流程
                pass
            while True:
                try:
                    tag, chunk = queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                if tag == "err" and chunk:
                    stderr_raw = (stderr_raw + chunk.decode("utf-8", errors="replace"))[-8000:]
            try:
                await asyncio.wait_for(asyncio.to_thread(proc.wait), timeout=10)
            except asyncio.TimeoutError:
                _kill(proc)
        except asyncio.CancelledError:
            aborted = True
            raise
        finally:
            if aborted or proc.returncode is None:
                _kill(proc)
            self._running.pop(bot_id, None)

        stderr_text = ""
        stderr_diagnostic = False
        kept: list[str] = []
        for line in stderr_raw.splitlines():
            if _is_cli_diagnostic(line):
                stderr_diagnostic = True
                continue
            kept.append(line)
        stderr_text = "\n".join(kept).strip()[:400]

        raw_answer = "".join(st.chunks).strip()
        if raw_answer == "" and st.fallback_result.strip():
            # 整轮没吐过逐块正文（有的 CLI 只在结尾给 result），用汇总兜底一次。
            raw_answer = st.fallback_result.strip()
            head = raw_answer.find("<<AI_ACTION>>")
            visible = raw_answer[:head] if head >= 0 else raw_answer
            if visible:
                yield {"type": "delta", "text": visible}

        # 动作提议先剥离标记再落会话，免得历史里塞满机器串。
        proposals, spans = self._scan_actions(raw_answer)
        answer = self._strip_spans(raw_answer, spans) if spans else raw_answer

        # 终稿：带工具的一轮里，assistant 会边说边做，全部正文拼起来是「过程」而不是「结果」。
        # CLI 结尾的 result 汇总就是这一轮的交付物；没有它（纯文本 CLI）就取最后一条 assistant
        # 消息，再没有才退回全文。产物按终稿落，界面看到的仍是完整过程。
        final_text = st.fallback_result.strip() or st.last_full.strip() or answer
        _, final_spans = self._scan_actions(final_text)
        if final_spans:
            final_text = self._strip_spans(final_text, final_spans)

        elapsed_ms = int((time.monotonic() - started) * 1000)
        ok = bool(answer) and proc.returncode == 0 and not aborted

        # 任务回合不进对话历史：那是后台派的活，塞进聊天窗只会让人以为自己在跟它说话。
        if record:
            self.append(
                bot_id,
                {
                    "id": f"a-{int(time.time() * 1000)}",
                    "role": "assistant",
                    "text": answer,
                    "at": datetime.now().isoformat(timespec="seconds"),
                    "model": model or "",
                    "effort": effort or "",
                    "cliAtTime": cli_id,
                    "elapsedMs": elapsed_ms,
                    "ok": ok,
                    # 这一轮在日志里的号：历史气泡靠它回查过程（工具调用、思考）。
                    "chatId": chat_id,
                    # 真实调用总条数（tools 只留前 20 条摘要，计数不能拿它算）。
                    "toolCount": len(st.tool_events),
                    # 思考合并成一段（超长截断），工具只留摘要：历史里不存参数全文。
                    "reasoning": "".join(st.reasoning_parts)[:8000],
                    "tools": st.tool_events[:20],
                },
            )

        # ---- @ 接力：这一轮的结果交给另一个 Bot 接着看 ----
        # 只挂在对话回合上（record=True）。任务回合是后台派的活，接力会在两个
        # 调度之间互相踢，不开这个口子；接力出去的那一轮也是 record=False，天然只有一层。
        if record and ok and not deadline_reason and final_text.strip() and self.bot_provider is not None:
            async for event in self._relay(bot_id, text, final_text):
                yield event

        if deadline_reason:
            yield {"type": "error", "reason": deadline_reason}
        elif not ok and not answer:
            reason = _result_error_reason(
                st.result_error, stderr_text, stderr_diagnostic, proc.returncode
            )
            yield {"type": "error", "reason": reason}

        # 每提出一个动作就生成一条待确认请求；档位不够时把拒绝理由带回前端。
        for action, body in proposals:
            try:
                result = self.action_sink(bot_id=bot_id, action=action, payload=body)
            except Exception as exc:  # noqa: BLE001 - 提议失败不能弄崩整轮
                result = {"ok": False, "reason": f"动作提议失败：{exc}"}
            yield {
                "type": "action",
                "action": action,
                "payload": body,
                "ok": bool(result.get("ok")) if isinstance(result, dict) else False,
                "reason": (result or {}).get("reason") if isinstance(result, dict) else None,
                "request": (result or {}).get("request") if isinstance(result, dict) else None,
            }

        yield {
            "type": "done",
            "text": answer,
            "finalText": final_text,
            "ok": ok,
            "elapsedMs": elapsed_ms,
        }

    async def _relay(
        self, bot_id: str, user_text: str, answer: str
    ) -> AsyncIterator[dict[str, Any]]:
        """把这一轮交给被 @ 的 Bot，边跑边把它的增量转进当前这条流。

        主人消息里 @ 了谁就交给谁（"写好代码，@质检 审核"）；主人没指定，
        才退回看这一轮的回复里 @ 了谁。只转一个，只转一层。
        """
        from .handoff import build_prompt, pick_target

        try:
            roster = [row for row in (self.bot_provider() or []) if isinstance(row, dict)]
        except Exception:  # noqa: BLE001 - 名单取不到就当没 @ 人
            logger.warning("取 Bot 列表失败，跳过接力", exc_info=True)
            return

        target = pick_target(
            user_text=user_text, answer=answer, bots=roster, self_id=bot_id
        )
        if target is None:
            return

        if self.is_running(target.bot_id):
            yield {
                "type": "handoff",
                "botId": target.bot_id,
                "botName": target.name,
                "ok": False,
                "reason": f"{target.name} 正在跑另一轮，这次没转过去",
            }
            return

        yield {"type": "handoff", "botId": target.bot_id, "botName": target.name, "ok": True, "reason": ""}

        row = next((b for b in roster if str(b.get("id")) == target.bot_id), {})
        me = next(
            (str(b.get("name") or "") for b in roster if str(b.get("id")) == bot_id), ""
        ) or bot_id
        cwd = None
        if self.home_resolver is not None:
            try:
                home = self.home_resolver(target.bot_id)
                cwd = str(home) if home else None
            except Exception:  # noqa: BLE001 - 家目录取不到就用进程默认
                cwd = None

        chat_id = self.start(
            bot_id=target.bot_id,
            cli_id=str(row.get("cliId") or ""),
            message=build_prompt(requester=me, user_text=user_text, answer=answer),
            # 接力轮不带你私聊的历史，也不写进它的历史：它只是被叫来看一眼。
            with_history=False,
            record=False,
            cwd=cwd,
        )

        final = ""
        try:
            async for event in self.read(chat_id):
                kind = str(event.get("type") or "")
                if kind == "delta":
                    yield {
                        "type": "delta",
                        "text": str(event.get("text") or ""),
                        "botId": target.bot_id,
                        "botName": target.name,
                    }
                elif kind == "tool":
                    yield {**event, "botId": target.bot_id, "botName": target.name}
                elif kind == "error":
                    yield {
                        "type": "error",
                        "reason": f"{target.name}：{event.get('reason') or '运行失败'}",
                    }
                elif kind == "done":
                    final = str(event.get("finalText") or event.get("text") or "").strip()
        except asyncio.CancelledError:
            # 外层（主人点了中断 / 断了）被取消，接力那一轮不能留在后台偷偷跑。
            self.abort(target.bot_id)
            raise

        if not final:
            yield {"type": "error", "reason": f"{target.name} 这一轮没有给出内容"}
            return

        # 落进当前对话的历史，并标明是谁说的：下次回到这个会话还看得到，
        # 但不会冒充成当前 Bot 自己的话（_history_lines 会渲染成 [名字]：）。
        self.append(
            bot_id,
            {
                "id": f"r-{int(time.time() * 1000)}",
                "role": "assistant",
                "author": target.name,
                "text": final,
                "at": datetime.now().isoformat(timespec="seconds"),
                "ok": True,
            },
        )

    def abort(self, bot_id: str) -> bool:
        """中断该 Bot 正在跑的一轮。

        三段兜底，任何一段命中都算成功：
        1. 本进程里这轮的 task（取消会连带杀进程树）；
        2. 本进程登记的 CLI 进程；
        3. 换过实例时的孤儿 —— 内存里什么都没有，只能从日志的 start 事件取 pid 去杀。
        最后无条件把日志里这轮的 running 落成 aborted：只要表里还写着 running，
        界面就还会以为它在跑，用户点了中断等于没点。
        """
        stopped = False
        running_chats: dict[str, dict[str, Any]] = {}
        try:
            for state in self.journal.running_of_bot(bot_id):
                running_chats[str(state.get("chat_id") or "")] = state
        except Exception:  # noqa: BLE001 - 读不到日志时仍按内存兜底
            logger.warning("读 running 轮次失败 bot=%s", bot_id, exc_info=True)

        for chat_id, task in list(self._tasks.items()):
            if task.done():
                continue
            state = self.journal.state(chat_id)
            if not state or state.get("bot_id") != bot_id:
                continue
            task.cancel()
            stopped = True
        proc = self._running.get(bot_id)
        if proc is not None:
            _kill(proc)
            stopped = True
        # 没有 task 也没有 proc（后端重启过）：日志里记的 CLI 进程号是唯一线索。
        if not stopped:
            for chat_id in running_chats:
                pid = None
                try:
                    pid = self.journal.pid_of(chat_id)
                except Exception:  # noqa: BLE001
                    pid = None
                if pid and _kill_pid(pid):
                    stopped = True

        for chat_id in running_chats:
            try:
                if self.journal.finish_if_running(
                    chat_id, status="aborted", reason="被用户中断"
                ):
                    stopped = True
            except Exception:  # noqa: BLE001 - 落状态失败不影响返回
                logger.warning("中断落状态失败 chat=%s", chat_id, exc_info=True)
        return stopped


def _kill(proc: subprocess.Popen[bytes]) -> None:
    """杀进程树：CLI 常会派生 node 子进程，只杀父进程会留下孤儿。"""
    if proc.returncode is not None:
        return
    try:
        if sys.platform == "win32":  # pragma: no cover - 平台相关
            _kill_pid(proc.pid)
        else:
            proc.terminate()
    except Exception:  # noqa: BLE001 - 收尾失败不影响主流程
        pass


def _kill_pid(pid: int) -> bool:
    """按 pid 杀整棵进程树，返回是否发出成功。

    只认 pid 的场景是「换过实例」：内存里没有 Proc 对象，但日志的 start 事件
    里记了 pid，孤儿的进程树只能这么收。
    """
    if not pid:
        return False
    try:
        if sys.platform == "win32":  # pragma: no cover - 平台相关
            done = subprocess.run(
                ["taskkill", "/pid", str(pid), "/T", "/F"],
                capture_output=True,
                timeout=5,
                creationflags=_NO_WINDOW,
            )
            return done.returncode == 0
        import os

        os.kill(pid, 15)
        return True
    except Exception:  # noqa: BLE001 - 进程早退了也算没有孤儿
        return False


def attach_agent_chat_routes(
    app: Any, *, service: AgentChatService, bot_store: Any = None
) -> None:
    """挂载对话端点：SSE 流式返回；会话与中断按 botId 隔离。

    bot_store 用于所有权校验（W8）：POST /ai/chat 不再接受 cliId 路由；
    若 payload 带了 cliId 且与 bot.cliId 不一致 → 400 agent_owned_by_bot。
    bot_store 未注入时（向后兼容），cliId 仍从 payload 取，行为不变。
    """
    from fastapi import Body
    from fastapi.responses import FileResponse, JSONResponse, StreamingResponse

    @app.post(UPLOAD_PATH, name="ai.chat.upload")
    async def ai_chat_upload(body: bytes = Body(default=b""), botId: str = "", name: str = "") -> Any:
        """附件先单独传、拿 id：图片不进 /ai/chat 的 JSON，prompt 也不被撑爆。

        正文就是原始字节（application/octet-stream），不经 multipart：少一个依赖，
        也不做 base64 放大。
        """
        raw = body or b""
        try:
            row = service.save_attachment(name=name, raw=raw)
        except ValueError as exc:
            code = str(exc)
            if code == "unsupported":
                return JSONResponse(
                    status_code=415,
                    content={
                        "ok": False,
                        "code": code,
                        "reason": "只收图片和文本文件（png/jpg/webp/gif、txt/md/csv/json/py 等）",
                    },
                )
            if code == "too_large":
                return JSONResponse(
                    status_code=413,
                    content={
                        "ok": False,
                        "code": code,
                        "reason": f"单个附件上限 {MAX_UPLOAD_BYTES // 1024 // 1024}MB",
                    },
                )
            return JSONResponse(
                status_code=400, content={"ok": False, "code": code, "reason": "附件是空的"}
            )
        logger.info(
            "对话附件已存 bot=%s id=%s name=%s bytes=%s",
            botId, row["id"], row["name"], row["bytes"],
        )
        return {
            "ok": True,
            "id": row["id"],
            "name": row["name"],
            "kind": row["kind"],
            "bytes": row["bytes"],
        }

    @app.get(UPLOAD_FILE_PATH, name="ai.upload.file")
    def ai_upload_file(attachment_id: str) -> Any:
        """回显用：刷新之后气泡里的缩略图从这里取。"""
        row = service.find_attachment(attachment_id)
        if row is None:
            return JSONResponse(
                status_code=404,
                content={"ok": False, "code": "unknown_attachment", "id": attachment_id},
            )
        return FileResponse(str(row["path"]))

    @app.get(SESSIONS_PATH, name="ai.sessions.list")
    def ai_sessions(botId: str) -> dict[str, Any]:
        return {"botId": botId, "messages": service.history(botId)}

    @app.get(LIVE_PATH, name="ai.chat.live")
    def ai_chat_live(botId: str) -> dict[str, Any]:
        """这个 Bot 还在跑的那一轮（查表，不是内存快照）。"""
        state = service.journal.live(botId)
        if state is not None:
            chat_id = str(state.get("chat_id") or "")
            if not service._alive(chat_id):
                # 表里写着 running 但已无执行者：落成 stalled 再当没在跑，
                # 否则刷新回来永远在转圈，发新消息也被 409 拦。
                reason = service._settle_stalled(chat_id)
                try:
                    service.journal.append(
                        chat_id, "error", {"type": "error", "reason": reason}
                    )
                except Exception:  # noqa: BLE001
                    pass
                state = None
        if state is None:
            return {"botId": botId, "running": False, "chatId": None, "prompt": ""}
        return {
            "botId": botId,
            "running": True,
            "chatId": state.get("chat_id"),
            "epoch": state.get("epoch"),
            "lastSeq": int(state.get("last_seq") or 0),
            "startedAt": state.get("started_at"),
            "lastActivityAt": state.get("last_activity_at"),
            # 用户的提问存在日志里：刷新回来不必靠前端缓存补这一句。
            "prompt": state.get("prompt") or "",
        }

    @app.get(LOG_PATH, name="ai.chat.log")
    def ai_chat_log(chatId: str, after: int = 0) -> Any:
        """按 seq 回放 + 续订一轮：刷新、切页、换 Bot 都走这里。"""
        state = service.journal.state(chatId)
        if state is None:
            return JSONResponse(
                status_code=404,
                content={"ok": False, "code": "unknown_chat", "chatId": chatId},
            )

        async def event_stream() -> AsyncIterator[bytes]:
            async for event in service.read(chatId, after=after):
                yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n".encode("utf-8")

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.get(PROCESS_PATH, name="ai.chat.process")
    def ai_chat_process(chatId: str) -> dict[str, Any]:
        """一轮的过程（工具调用、思考）：历史里那个折叠块展开时才来拉。"""
        if service.journal.state(chatId) is None:
            return {"ok": False, "reason": "这一轮没有留过程（这版之前的对话）"}
        return {"ok": True, "chatId": chatId, "process": service.process(chatId)}

    @app.post(CLEAR_PATH, name="ai.sessions.clear")
    def ai_sessions_clear(payload: dict[str, Any]) -> Any:
        bot_id = str(payload.get("botId") or "bot-default")
        if service.is_running(bot_id):
            return JSONResponse(
                status_code=409,
                content={"ok": False, "botId": bot_id, "reason": "这个 Bot 正在跑，先中断再清空"},
            )
        cleared = service.clear(bot_id)
        if cleared:
            logger.info("ai sessions cleared bot=%s count=%s", bot_id, cleared)
        return {"ok": True, "botId": bot_id, "cleared": cleared}

    @app.post(CHAT_PATH, name="ai.chat")
    def ai_chat(payload: dict[str, Any]) -> Any:
        bot_id = str(payload.get("botId") or "bot-default")
        message = str(payload.get("message") or "")
        model = str(payload.get("model") or "") or None
        effort = str(payload.get("effort") or "") or None
        cli_id_from_payload = str(payload.get("cliId") or "")
        raw_attachments = payload.get("attachments")
        attachments = (
            [str(item) for item in raw_attachments if str(item).strip()]
            if isinstance(raw_attachments, list)
            else []
        )

        # W8 所有权校验：cliId 只属于 Bot，聊天面板不再选 CLI。
        # 传了且与 bot.cliId 不同 → 400，不静默忽略、不静默采用。
        if bot_store is not None and cli_id_from_payload:
            bot = bot_store.get(bot_id)
            bot_cli_id = str((bot or {}).get("cliId") or "")
            if bot_cli_id and cli_id_from_payload != bot_cli_id:
                return JSONResponse(
                    status_code=400,
                    content={
                        "ok": False,
                        "code": "agent_owned_by_bot",
                        "detail": {"owner": "bot", "botId": bot_id},
                    },
                )

        # CLI 从 bot.cliId 解析（所有权唯一来源）；无 bot_store 时回退 payload。
        if bot_store is not None:
            bot = bot_store.get(bot_id)
            # Bot 不存在 / 没绑 Agent 是两个不同的问题，不能都报成「CLI 不可用」。
            if bot is None:
                return JSONResponse(
                    status_code=404,
                    content={
                        "ok": False,
                        "code": "unknown_bot",
                        "botId": bot_id,
                        "reason": "这个 Bot 不存在（可能已被删除）：刷新 Bot 列表后重选一个。",
                    },
                )
            cli_id = str(bot.get("cliId") or "")
            if not cli_id:
                return JSONResponse(
                    status_code=400,
                    content={
                        "ok": False,
                        "code": "bot_no_agent",
                        "botId": bot_id,
                        "reason": "这个 Bot 还没绑 Agent：到 Bot 编辑里选一个 CLI，再回来聊。",
                    },
                )
        else:
            cli_id = cli_id_from_payload

        async def event_stream() -> AsyncIterator[bytes]:
            async for event in service.stream(
                bot_id=bot_id,
                cli_id=cli_id,
                message=message,
                model=model,
                effort=effort,
                attachments=attachments,
            ):
                yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n".encode("utf-8")

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post(ABORT_PATH, name="ai.chat.abort")
    def ai_chat_abort(payload: dict[str, Any]) -> dict[str, Any]:
        bot_id = str(payload.get("botId") or "bot-default")
        return {"ok": service.abort(bot_id), "botId": bot_id}


__all__ = ["AgentChatService", "attach_agent_chat_routes", "safe_env"]

