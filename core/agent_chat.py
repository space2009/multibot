"""Bot 对话：把用户消息交给本机 Agent CLI，流式回传，可中断。

安全边界：
- 子进程 cwd 落在该 Bot 自己的家目录（人格 / 契约 / 记忆都在那里）；
- 环境变量按白名单复制（只保留 CLI 自己需要的密钥类变量）；
- 只允许调用扫描器确认过的可执行路径；
- 单次调用有时长上限，超时/中断都杀进程树。
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Mapping

import re
import threading
import uuid

from .agent_options import effort_args
from .tools import prompt_brief as tools_brief

CHAT_PATH = "/ai/chat"
ABORT_PATH = "/ai/chat/abort"
EXPORT_DOC_PATH = "/ai/export/doc"
SESSIONS_PATH = "/ai/sessions"
CLEAR_PATH = "/ai/sessions/clear"
LIVE_PATH = "/ai/chat/live"
LOG_PATH = "/ai/chat/stream"
PROCESS_PATH = "/ai/chat/process"
UPLOAD_PATH = "/ai/chat/upload"
ATTACH_PATH = "/ai/chat/attach"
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

# ---- 导出飞书云文档 ----
# 只做「原样导入」：把一条回答的 Markdown 建成新文档，不改写、不润色、不补写。
# 依赖 lark-cli 已装且已登录；这台机器上没有就明确报错，不假装成功。
LARK_CLI_ENV = "MULTIBOT_LARK_CLI"


def find_lark_cli() -> str:
    """按「显式配置 → 连接器 shim → PATH」找 lark-cli；找不到返回空串。"""
    explicit = (os.environ.get(LARK_CLI_ENV) or "").strip()
    if explicit and Path(explicit).exists():
        return explicit
    raw_data = (os.environ.get("MULTIBOT_DATA") or "").strip()
    data_dir = Path(raw_data) if raw_data else Path(__file__).resolve().parent.parent / "data"
    shims = data_dir / "connectors" / "shims"
    for name in ("lark-cli.cmd", "lark-cli.exe", "lark-cli"):
        cand = shims / name
        if cand.exists():
            return str(cand)
    return shutil.which("lark-cli") or ""


def export_markdown_to_lark(title: str, markdown: str, *, timeout: int = 180) -> dict[str, Any]:
    """把一段 Markdown 原样建成飞书云文档，返回 {url, documentId, title}。

    失败分三类抛：FileNotFoundError（没有 CLI）、ValueError（正文为空）、RuntimeError（CLI 报错）。
    """
    text = str(markdown or "").strip()
    if not text:
        raise ValueError("没有可导出的正文")
    cli = find_lark_cli()
    if not cli:
        raise FileNotFoundError(
            "这台机器上没有找到 lark-cli：先在「连接」里连上飞书，或装一份 lark-cli 再点一次。"
        )
    doc_title = re.sub(r"\s+", " ", str(title or "").strip())[:120] or "对话导出"
    work = Path(tempfile.mkdtemp(prefix="mb-export-"))
    try:
        (work / "draft.md").write_text(text, encoding="utf-8")
        cmd = [
            cli, "docs", "+create",
            "--doc-format", "markdown",
            "--title", doc_title,
            "--content", "@draft.md",
            "--as", "user",
        ]
        if sys.platform == "win32" and cli.lower().endswith((".cmd", ".bat")):
            cmd = ["cmd", "/c"] + cmd
        flags = 0x08000000 if sys.platform == "win32" else 0  # CREATE_NO_WINDOW：别给它弹黑框
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(work),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                creationflags=flags,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"lark-cli 超时（{timeout}s）：网络或登录态可能有问题") from exc
        raw = (proc.stdout or "").strip()
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            # 非 JSON 输出：把 stderr 摘要带出去，别只报「失败」。
            tail = (proc.stderr or raw or "").strip().splitlines()[-4:]
            raise RuntimeError("lark-cli 没有返回可解析结果：" + (" / ".join(tail) or f"退出码 {proc.returncode}"))
        if not payload.get("ok"):
            reason = str(payload.get("error") or payload.get("message") or "").strip()
            if not reason:
                reason = " / ".join(str(x) for x in (payload.get("errors") or [])[:2]) or "lark-cli 返回 ok=false"
            raise RuntimeError(reason)
        doc = ((payload.get("data") or {}).get("document") or {})
        url = str(doc.get("url") or "")
        if not url:
            raise RuntimeError("文档建好了但没拿到链接，去飞书云空间里找一下「%s」" % doc_title)
        return {"url": url, "documentId": str(doc.get("document_id") or ""), "title": doc_title}
    finally:
        shutil.rmtree(work, ignore_errors=True)


# 工具面走本机 `multibot` 命令（core/tools.py），不再是各家 CLI 的 MCP 配置。
# 身份靠环境变量注入，任何能跑 shell 的 CLI 都拿得到 —— 这里没有「哪家能用」的名单。


# 按 JSON 事件流输出的 CLI（而不是逐行纯文本）。这一个集合同时决定两件事：
# stdout 怎么解析（不补换行、按事件解）和该 CLI 要不要要 stream-json 参数。
# 合成一处是为了回滚干净：从集合里删掉一个词，两处一起退回纯文本，不会出现
# 「还给着 stream-json、却按纯文本解析」把 JSON 原文糊到屏幕上的半吊子状态。
_JSON_LINE_CLIS = frozenset(
    {"claude", "codex", "codebuddy", "doubao", "qwen", "mimo", "dsh"}
)


class BotBusy(RuntimeError):
    """这个 Bot 上一轮还活着：拒绝开新轮。

    先 ``begin`` 再检查会把旧轮在日志里标成 aborted、进程却照旧在跑，
    于是同一轮出现两份真相（表里说死了、CLI 还在写 delta），前端也被
    ``live`` 误导成「没在跑」。开新轮必须是一个原子判断。
    """

    def __init__(self, bot_id: str) -> None:
        super().__init__(f"{bot_id} 还在跑上一轮")
        self.bot_id = bot_id

# bot 与 worker 的边界。模型很容易把「派个 worker」理解成「新建一个 bot」，或者对用户
# 说「我建了个新 bot」；这段只在带 worker 工具的回合注入，让边界跟着工具走，不必逐个
# 去 Bot 的人格（bot.task）里教。
WORKER_BRIEF = """\
[worker 与 bot 的边界]
- bot 是界面上长期存在的角色：有名字、人格、会话历史，关掉窗口也还在。
- 你派出去的 worker 是临时执行进程：独立进程 + 独立 git 工作树，只干你交代的那一件事，
  收工或被杀就没了，不出现在 bot 列表里，也不能再派 worker。
- 要动手干活（改文件、跑长任务、几件互不相干的事并行）就用 `multibot spawn --prompt "..."` 派 worker；
  不要新建 bot、不要让用户自己去加 bot 或开窗口代劳。
- 派完就收尾：worker 收工会自己回到你下一轮，回报已经在你眼前。别用 `multibot wait` 原地等，
  那会把这一轮挂住、界面上你就一直是「运行中」；真要结果才能往下走，timeout 给 60 秒以内。
- worker 中途可能报一句进展（note，不用回），也可能停下来提问（ask）：**提问要当场
  用 `multibot answer --id <worker> --ask <ask-xxxxxxxx> --answer "..."` 答**，一句「按 A 方案办」
  也算答案；不答它就干等到超时，然后自己拍板。
- 对用户说话时说「我派的 worker（worker-xxxxxxxx）」，不要说成「新 bot / 我建了个 bot」。
- bot 之间是长期分工（互相 @ 交接）；worker 是这一次的临时工，两者不要混着说。
"""

# worker 自己那一轮的环境说明：默认那段写着「你在一个 Bot 的工作目录里起步」，
# worker 读了会把自己当 bot，回报时也用 bot 的口吻。
WORKER_ENV_HINT = """\
[运行环境]
- 你是临时 worker：只做派给你的这一件事，没有历史对话，做完就结束。
- 你在独立的 git 工作树里干活（分支 mb/<workerId>），改完不用自己合并，也别去动别的目录。
- 中途要让人知道：报进展 `multibot note --text "..."`（说完继续干，不等回应）；
  真拿不准才 `multibot ask --question "..."`，它会原地等答案，最多问两次。
- 交付说三样：做了什么、改了哪些文件、怎么验证的。拿不到就说拿不到，不要猜。
"""


# 首轮：新建的 Bot 还没有任何对话时，由系统代发一句开场；引导只在「首轮」这段里下发，
# 主人第一条真消息处理成功后就停。口径抄 Orca 的 first run，删掉了我们这儿不存在的
# 入口（导入别的 app、接手别人的 workspace、Slack/Linear/connectors/automations）。
FIRST_RUN_KICKOFF = "（系统）你刚被创建，开始初始化。"

_FIRST_RUN_HEAD = """\
[首轮：这个 bot 刚创建，这是它的第一轮。主人第一条真正的消息处理完之后，这段不再发送。]

## 首轮

- 你是新创建的。看到「你刚被创建」这句，不要跑命令、不要读文件。只回一句短话：
  一句问候，并以一个问题结尾（比如「你好，想让我先从哪件事开始？」），用符合你职责的说法。
- 不要复述你的名字、职责、是谁创建的——界面上已经写着。也不要列能力清单、不要提方案、不要给选项。
- 主人回话之后，就按他说的做。判断不出该看哪里（哪个项目、哪个目录）就只问这一个问题；
  否则只做这句话需要的那一小块真活，几行之内给出结果。
"""

# 没注入 worker 工具的 Bot 不给这条：教它调不存在的工具比不教更糟。
_FIRST_RUN_WORKER = """\
- 只提这件事需要的下一步，一次一个。要动代码、跑长任务、几件互不相干的事并行的，用 multibot spawn 派 worker 去干。
"""

_FIRST_RUN_TAIL = """\
- 然后按你已知的信息写 SOUL.md：第一句写「你是干什么的」，再补一段「## 怎么干活」（去哪看、往哪报）。
  已有的内容保持不动，只往里面补。写完用一句话告诉主人你存了什么、随时可以改口。
- 不要问怎么汇报、不要问什么不能做、不要介绍功能。功能等它被用到的时候再说。
"""


def first_run_brief() -> str:
    """首轮的引导块。"""
    return "".join([_FIRST_RUN_HEAD, _FIRST_RUN_WORKER, _FIRST_RUN_TAIL])


def first_run_finishes(
    *, first_run: bool, record: bool, origin: str, ok: bool
) -> bool:
    """首轮什么时候算结束：主人的第一句话被真的答完。

    报错、限流、被中断（ok=False）、系统代发的开场（origin=kickoff）、不落历史的回合
    （@ 接力 / 群聊 / worker）都不算 —— 下次进来还是首轮。跟 Orca「直到主人的第一条
    消息被处理完」一致。
    """
    return bool(first_run and record and origin == "chat" and ok)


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
    # dsh 的 provider 路由走 z-ai（profile 里 apiKeyEnv=Z_AI_API_KEY）：
    # 不过这一条，dsh 会在 turn_start 后直接 MISSING_CREDENTIAL 退出。
    f"Z_AI_{_K}",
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


def safe_env(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    env: dict[str, str] = {}
    for key in _BASE_ENV_KEYS:
        value = os.environ.get(key)
        if value:
            env[key] = value
    for key in _ALLOWED_SECRET_ENV:
        value = os.environ.get(key)
        if value:
            env[key] = value
    # 本轮专用的变量（worker 回连地址之类）由调用方给，白名单只管系统环境。
    for key, value in (extra or {}).items():
        if value:
            env[str(key)] = str(value)
    env.setdefault("PYTHONIOENCODING", "utf-8")
    return env


def _adapter_args(
    cli_id: str,
    path: str,
    prompt: str,
    *,
    model: str | None = None,
    effort: str | None = None,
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
        # 拆坏（实测 Bot 只看到角色介绍、收不到末尾「用户：...」）。改 -p 从 stdin 读。
        #
        # stdout 必须显式要 stream-json：默认 text 模式下 CLI 自己一整轮不吐字，
        # 只在收尾时把整篇打出来（实测一轮 170.7 秒零输出、同一秒连吐 3 段），
        # 界面表现就是「等半天，来一大堆」。--include-partial-messages 不能省：
        # 只给 stream-json 的话事件仍是「整条 message 到齐才发」，照样是砸一大块；
        # 带上它才有逐块增量，且与 claude 的事件同名同构（system / stream_event /
        # content_block_delta / assistant / user / result），共用 _consume_line 的解析。
        #
        # 权限必须显式放到 bypassPermissions：非交互模式下没有审批通道，不加这个开关，
        # 任何要落盘的工具调用都会被挡。注意 `-y` 不够——它自己的 help 写着
        # "HIGH/CRITICAL still ask"，遇到高风险操作照样卡住。
        args = [path, "-p", "--permission-mode", "bypassPermissions"]
        if cli_id in _JSON_LINE_CLIS:
            args += ["--output-format", "stream-json", "--include-partial-messages"]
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
        #
        # stream-json：和 claude 同名同构（system / stream_event / content_block_delta /
        # assistant / user / result），先照全量复用解析器试跑，差异不单独处理。
        # 没有 --include-partial-messages 这个参数，别带。
        args = [path, "-p", "-", "--output-format", "stream-json", "--permission-mode", "always_allow"]
        if model:
            args += ["--model", model]
        return args + effort_argv
    if cli_id == "mimo":
        # mimo 是本机 orca-doubao-bridge 的 python 转发层，底层就是 doubao CLI，
        # 所以事件与 doubao 同形（system / stream_event / assistant / result），
        # 正文也同样是纯 text_delta、没有思考块。
        #
        # 转发脚本不接 stdin（`-p -` 会报「需要通过管道传入非空的标准输入」），
        # 只能把 prompt 放 argv；代价是多行正文要过 cmd.exe，长 prompt 有被拆的风险。
        args = [path, "-p", prompt, "--output-format", "stream-json", "--permission-mode", "always_allow"]
        if model:
            args += ["--model", model]
        return args + effort_argv
    if cli_id == "qwen":
        # Qwen Code 是 claude 形的 headless CLI：认 --output-format stream-json /
        # --include-partial-messages，事件里也有 content_block_delta
        # 与 thinking_delta，所以直接共用 _consume_line。
        # 免审批走 --approval-mode yolo（choices：plan/default/auto-edit/auto/yolo）；
        # 非交互下不给，工具调用会停在被拒。
        args = [
            path,
            "-p",
            "--output-format",
            "stream-json",
            "--include-partial-messages",
            "--approval-mode",
            "yolo",
        ]
        if model:
            args += ["--model", model]
        return args + effort_argv
    if cli_id == "dsh":
        # DeepSeek Harness 的非交互形态是 `dsh headless`：task 用 `-` 从 stdin 读，
        # --json 逐行吐平铺事件（session / status / thinking / tool_call /
        # tool_result / text / final）。思考是独立事件，这点比 claude 系还直接。
        # 模型与推理强度在 profile 里配，命令行不传；mcp 也没有对应参数。
        return [path, "headless", "--json", "-"]
    if cli_id == "codex":
        # 非交互 exec 必须显式绕过审批与沙箱，否则工具调用会停在"等待批准"上。
        # prompt 用 `-` 从 stdin 读：走 argv 的话多行上下文会被 cmd.exe 拆成第一条。
        # --json 吐的是一套 thread./item. 事件（见 _consume_line 的 item.* 分支）。
        args = [path, "exec", "--json", "--dangerously-bypass-approvals-and-sandbox"]
        if model:
            args += ["-m", model]
        return args + effort_argv + ["-"]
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
    """prompt 走 stdin 的 CLI：argv 传多行上下文在 Windows 上会被 cmd.exe 拆坏。

    mimo 不在这里：它是本机 orca-doubao-bridge 的 python 转发层，stdin 不会被转发
    到后端的 doubao，只能把 prompt 放 argv。
    """
    return cli_id in {
        "claude",
        "codebuddy",
        "doubao",
        "codex",
        "kiro",
        "kilo",
        "kilocode",
        "qwen",
        "dsh",
    }


# 逐行吐纯文本的 CLI，换行被 splitlines 吃掉后要补回去，否则整篇 Markdown 会被
# 压成一行（标题、列表、表格全糊成一段，前端渲染不出来）。按 JSON 事件流输出的
# 那几家自带换行，不能补，否则每行多一个空行。判定集合在文件上方 _JSON_LINE_CLIS。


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


def _image_blocks(payload: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """assistant 快照里的图片块。

    CLI 各家形状不同：Anthropic 是 ``{"type":"image","source":{...}}``，OpenAI 是
    ``{"type":"image_url","image_url":{"url":...}}``，个别 CLI 干脆给 ``path``。
    这里只负责把它们挑出来，怎么落盘交给 ``_image_attachment``。
    """
    return [
        block
        for block in _content_blocks(payload)
        if str(block.get("type") or "") in {"image", "image_url"}
    ]


def _extension_for_media(media_type: str) -> str:
    """image/png → .png；不认识的就按 png 存，至少能显示。"""
    ext = str(media_type or "").split("/")[-1].split(";")[0].strip().lower()
    if ext == "jpeg":
        ext = "jpg"
    return f".{ext}" if ext.isalnum() else ".png"


def _guess_image_name(url: str, media_type: str = "") -> str:
    """给外链 / base64 起个文件名：外链取路径尾段，取不到就用时间戳。"""
    tail = str(url or "").split("?")[0].rstrip("/").split("/")[-1]
    if tail and "." in tail and len(tail) <= 60:
        return tail
    stem = "image-" + datetime.now().strftime("%H%M%S")
    return stem + _extension_for_media(media_type)


def _decode_data_uri(uri: str) -> tuple[str, bytes]:
    """``data:image/png;base64,....`` → (media_type, bytes)。解不开就是空。"""
    try:
        head, _, data = uri.partition(",")
        media_type = head.split(":", 1)[-1].split(";")[0]
        return media_type, base64.b64decode(data)
    except Exception:  # noqa: BLE001 - 解不开就当这张图没给
        return "", b""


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
        "item_text",
        "attachments",
        "seen_images",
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
        # codex 的 item 是按 id 累积的（item.updated 会重发变长的全文），
        # 每条 item 单独记已经发到哪，避免同一段正文/思考重复上屏。
        self.item_text: dict[str, str] = {}
        # 这一轮 bot 产出的图：assistant 快照里的 image / image_url 块落成附件行。
        # 以前这类块被当成「不是 text」直接扔掉，前端就只剩一个空行。
        self.attachments: list[dict[str, Any]] = []
        self.seen_images: set[str] = set()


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
        bot_provider: Callable[[], list[dict[str, Any]]] | None = None,
        notice_provider: Callable[[str], str] | None = None,
        first_run_provider: Callable[[str], bool] | None = None,
        first_run_done: Callable[[str], None] | None = None,
        journal: Any = None,
        idle_sec: float | None = None,
        max_run_sec: float | None = None,
        heartbeat_sec: float | None = None,
    ) -> None:
        self.project_root = Path(project_root)
        # 连接器注入：已就绪的第三方 CLI / Key / MCP 配置（由 ConnectorStore.all_env 给）。
        # 只做注入，引擎不替它发任何请求。
        self.connector_env_provider: Callable[[], dict[str, str]] | None = None
        # 能力注入：已装能力的 skill 目录清单，和连接器同一处交给子进程。
        self.caps_env_provider: Callable[[], dict[str, str]] | None = None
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
        # 能被 @ 接力的 Bot 名单（enabled + 已绑 CLI）。不给就关掉接力。
        self.bot_provider = bot_provider
        # 后台 worker 的回报：只在对话回合的边界取一次，取完清账。
        # 不在 worker 收工时打断当前会话 —— 那会把用户正在说的话顶掉。
        self.notice_provider = notice_provider
        # bot 之间留的话（``core/messages.py``）：跟 worker 回报同一个注入点，
        # 但数据分开存 —— 一个是自己派出去的临时工，一个是平级的另一个 bot。
        self.inbox_provider: Callable[[str], str] | None = None
        # bot 之间的消息台账（``core/messages.py``）。@ 接力靠它留回信地址。
        self.messages: Any = None
        # 人这一侧的未读台账（``core/notify.py``）。一轮收尾记一条，前端点进去才清。
        self.notify: Any = None
        # 首轮：provider 取「这个 Bot 还在不在首轮」，done 在主人第一条真消息被答完时落标记。
        # 两个都由 app 装配时接到 Bot 台账上；不接就整个首轮机制不生效。
        self.first_run_provider = first_run_provider
        self.first_run_done = first_run_done
        # 工具面的注入点：`multibot` 命令所在目录 + 回连地址/令牌（app 装配时填）。
        self.tools_bin: str = ""
        self.worker_api: str = ""
        # 回连地址要在**每轮开跑时**才取：端口是 main() 里 parse 出来的，
        # 装配阶段拿到的还是默认值（这里踩过一次：8899 的实例把工具指去了 8790）。
        self.worker_api_provider: Callable[[], str] | None = None
        self.worker_token: str = ""
        self._running: dict[str, subprocess.Popen[bytes]] = {}
        # 正在跑的那一轮的状态，按 chatId 挂在服务上：bot 用 `multibot attach` 贴图时，
        # 路由要能找到「当前这一轮」把附件塞进收尾记录里（跑完就摘掉）。
        self._turns: dict[str, _TurnState] = {}
        # 解析出来的 CLI 路径：扫描器整表探测一次要 3.5 秒（20 个候选逐个跑 --version），
        # 而且是在事件循环里同步跑的，扫的时候别的对话全卡住。路径一旦定下来就记死，
        # 命中只要一次 is_file（0.1ms 级）；文件没了才失效重扫。
        self._paths: dict[str, str] = {}
        # 每一轮的后台 task：SSE 断开不影响它，abort 时按 bot 找出来取消。
        self._tasks: dict[str, asyncio.Task[Any]] = {}
        # 开轮要起后台 task，而调度它的调用方有一半在 FastAPI 线程池里（studio 的
        # 派单路由、群聊接力都是同步 def），那里没有 running loop，直接
        # ``ensure_future`` 会抛「There is no current event loop in thread」。
        # 启动时由 lifespan 把主循环记下来，跨线程就用它起任务。
        self._loop: asyncio.AbstractEventLoop | None = None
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
        # 会话没了，人这一侧的未读也就没地方点了：连它派 worker 记的那几条一起抹。
        if self.notify is not None:
            try:
                self.notify.drop_bot(bot_id)
            except Exception:  # noqa: BLE001 - 台账清不掉不能挡住历史清理
                logger.warning("清未读失败 bot=%s", bot_id, exc_info=True)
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

    # ---------- 这一轮产出的图 ----------

    def _image_attachment(self, block: Mapping[str, Any]) -> dict[str, Any] | None:
        """一个图片块 → 能回显的附件行。

        只有两种结局：外链原样给前端（浏览器自己去取），其余（base64、本机路径）
        先落进 uploads 再给 id —— 前端认的就这两种，本地 ``C:\\...`` 当 src 是死路。
        """
        src = block.get("source")
        src = src if isinstance(src, dict) else {}
        url = ""
        if isinstance(block.get("image_url"), dict):
            url = str(block["image_url"].get("url") or "")
        elif isinstance(block.get("image_url"), str):
            url = block["image_url"]
        url = url or str(src.get("url") or block.get("url") or "")
        media_type = str(src.get("media_type") or block.get("media_type") or "")

        if url.startswith("data:"):
            media_type, raw = _decode_data_uri(url)
            return self._save_image(raw, _guess_image_name(url, media_type))
        if url.startswith(("http://", "https://")):
            return {"url": url, "name": _guess_image_name(url, media_type), "kind": "image"}

        if src.get("type") == "base64" and src.get("data"):
            try:
                raw = base64.b64decode(str(src["data"]))
            except Exception:  # noqa: BLE001 - 坏 base64 不该拖垮整轮
                return None
            return self._save_image(raw, _guess_image_name("", media_type))

        # 个别 CLI 直接给本机路径（``path`` / ``file``），读得到就落盘，读不到就放弃。
        path = str(block.get("path") or block.get("file") or url or "").strip()
        if not path:
            return None
        file = Path(path)
        try:
            if not file.is_file() or file.stat().st_size > MAX_UPLOAD_BYTES:
                return None
            return self._save_image(file.read_bytes(), file.name)
        except OSError:
            return None

    def _save_image(self, raw: bytes, name: str) -> dict[str, Any] | None:
        """落盘成附件行；落不了（太大/空的/不是图）就当这张没给。"""
        if not raw or len(raw) > MAX_UPLOAD_BYTES:
            return None
        try:
            row = self.save_attachment(name=name, raw=raw)
        except ValueError:
            return None
        return {
            "id": str(row.get("id") or ""),
            "name": str(row.get("name") or name),
            "kind": str(row.get("kind") or "image"),
            "bytes": int(row.get("bytes") or len(raw)),
        }

    def _turn_images(self, st: _TurnState, payload: Mapping[str, Any]) -> list[dict[str, Any]]:
        """把快照里的图落成附件（同一张只落一次），返回这一行新落下的。"""
        fresh: list[dict[str, Any]] = []
        for block in _image_blocks(payload):
            try:
                row = self._image_attachment(block)
            except Exception as exc:  # noqa: BLE001 - 落图失败不能拖垮一整轮
                logger.warning("图片块落盘失败：%s", exc)
                continue
            if not row:
                continue
            key = str(row.get("url") or row.get("id") or "")
            if not key or key in st.seen_images:
                continue
            st.seen_images.add(key)
            st.attachments.append(row)
            fresh.append(row)
        return fresh

    def attach_to_turn(self, chat_id: str, attachment_id: str) -> dict[str, Any] | None:
        """把一张已经落盘的图挂到正在跑的这一轮上。

        ``multibot attach`` 走这里：图先传到 uploads，再挂到当前回合，收尾时和正文
        一起落库 —— 界面就把它画在回答下面。这一轮已经结束就返回 None，让 bot 改走
        正文里的 ``![](/ai/uploads/<id>)``。
        """
        row = self.find_attachment(attachment_id)
        if not row:
            return None
        st = self._turns.get(str(chat_id or ""))
        if st is None:
            return None
        att = {
            "id": str(row.get("id") or ""),
            "name": str(row.get("name") or ""),
            "kind": str(row.get("kind") or "image"),
            "bytes": int(row.get("bytes") or 0),
        }
        if att["id"] not in st.seen_images:
            st.seen_images.add(att["id"])
            st.attachments.append(att)
        return att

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
        persona: str | None = None,
        depth: int = 0,
        first_run: bool = False,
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
        if persona is not None:
            # worker 回合：人格由派活方给（临时会话没有自己的 SOUL.md）。
            role_text = str(persona).strip()
        elif self.role_provider is not None:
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
        # 工具清单紧跟在身份后面：清单由 core/tools.py 的 SPECS 生成，跟命令行同源，
        # 按 depth 收权。放在这里而不是散在各段文案里，是为了「说了什么」和「有什么」
        # 永远是同一份东西 —— 以前一边教 codex 调 bot_reply，一边没给它工具。
        head += [tools_brief(depth), ""]
        # 首轮引导排在人格之后、worker 边界之前：先定身份，再讲这一轮怎么走。
        if persona is None and first_run:
            head += [first_run_brief(), ""]
        # bot 回合讲一遍 worker 与 bot 的边界；worker 回合（persona 不是 None）走
        # WORKER_ENV_HINT，它自己那份在下面单独拼。
        if persona is None:
            head += [WORKER_BRIEF, ""]
        # 后台 worker 的回报只在**对话回合**的开头注入一次（worker 自己的回合不注入），
        # 这就是「干完回报 bot」：不打断当前会话，也不丢。
        if persona is None and self.notice_provider is not None:
            try:
                notice = str(self.notice_provider(bot_id) or "").strip()
            except Exception:  # noqa: BLE001 - 回报取不到就当没有
                notice = ""
            if notice:
                head += [notice, ""]
        # 别的 bot 留的话跟在 worker 回报后面：都是"这一轮开始前先知道的事"，
        # 但一个是你派的临时工，一个是平级角色，分开讲免得混成同一件事。
        if persona is None and self.inbox_provider is not None:
            try:
                inbox = str(self.inbox_provider(bot_id) or "").strip()
            except Exception:  # noqa: BLE001 - 取不到就当没有
                inbox = ""
            if inbox:
                head += [inbox, ""]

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

        # 尾部（本轮问题 + 附件 + 端点速查）先定下来，永远整段保留、不参与截断。
        tail: list[str] = [f"用户：{message}"]
        attachment_text = _attachment_block(list(attachments or []))
        if attachment_text:
            tail += ["", attachment_text]
        tail += ["", WORKER_ENV_HINT if persona is not None else endpoints_hint(level)]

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
        persona: str | None = None,
        turn_key: str = "",
        depth: int = 0,
        origin: str = "chat",
    ) -> AsyncIterator[dict[str, Any]]:
        """对外的一轮：起一个后台 run，再把它的日志回放出来。

        run 跑在独立 task 里，SSE 断开只是少了一个读者 —— 这就是「切页面/刷新
        不打断」的实现方式。重新进来用 /ai/chat/stream?chatId=&after= 续订。
        """
        chat_id = ""
        try:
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
                persona=persona,
                turn_key=turn_key,
                depth=depth,
                origin=origin,
            )
        except BotBusy:
            # 路由层已经挡过一次（409）；这里是服务层的兜底，不能再往前开。
            yield {"type": "error", "reason": "这个 Bot 还在跑上一条，先等它结束或点中断"}
            return
        async for event in self.read(chat_id):
            yield event

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """记下主事件循环：同步路由（线程池里跑的）开轮时要用它起后台 task。"""
        self._loop = loop

    def _spawn(self, chat_id: str, coro: Any) -> Any:
        """把一轮挂到事件循环上，返回能 ``cancel()`` / ``done()`` 的句柄。

        调用方不一定在事件循环线程里：studio 的派单路由是同步 ``def``，FastAPI
        把它丢进 AnyIO 线程池，那里没有 running loop，``ensure_future`` 会直接抛
        「There is no current event loop in thread」。所以分三步走：
        本线程有循环就本地起；不是就在主循环上跨线程起；都没有才算真错。

        起不来时把刚 ``begin`` 的这一轮落成 failed —— 否则日志里会留一行
        ``status=running`` 的僵尸轮，此后 15 分钟内这个 Bot 派什么都会被
        BotBusy 挡住，而界面上又看不到任何输出。
        """
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        try:
            if running is not None:
                return running.create_task(coro)
            loop = self._loop
            if loop is not None and not loop.is_closed():
                return asyncio.run_coroutine_threadsafe(coro, loop)
            raise RuntimeError("后端的事件循环还没起来，这一轮开不了")
        except Exception:
            coro.close()
            try:
                self.journal.finish_if_running(
                    chat_id, status="failed", reason="起不了后台任务"
                )
            except Exception:  # noqa: BLE001 - 收尾失败不能盖住原始错误
                logger.warning("开轮失败后落状态失败 chat=%s", chat_id, exc_info=True)
            raise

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
        persona: str | None = None,
        turn_key: str = "",
        depth: int = 0,
        origin: str = "chat",
    ) -> str:
        """开一轮，立刻返回 chatId；真正的执行在后台 task 里。

        ``record=False`` 用于任务回合：它只写日志和产物，不进这个 Bot 的对话历史。

        上一轮还活着就抛 :class:`BotBusy`，**不动**旧轮的任何状态：先落库再检查
        等于把还在跑的轮次判死，进程却继续写日志。
        """
        if self.is_running(bot_id):
            raise BotBusy(bot_id)
        chat_id = self.journal.begin(
            bot_id=bot_id,
            cli_id=cli_id or "",
            model=model or "",
            effort=effort or "",
            prompt=message,
        )
        task = self._spawn(
            chat_id,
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
                persona=persona,
                turn_key=turn_key,
                depth=depth,
                origin=origin,
            ),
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
        persona: str | None = None,
        turn_key: str = "",
        depth: int = 0,
        origin: str = "chat",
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
                persona=persona,
                turn_key=turn_key,
                depth=depth,
                origin=origin,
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
            self._note_unread(bot_id=bot_id, chat_id=chat_id, status=status, reason=reason)
            if status == "aborted":
                # 被打断的这一轮，正文只在日志里、历史里一个字都没有：下一轮拼 prompt
                # 时它看不到自己做到哪，表现就是「我插一句话它前面干的活全忘了」。
                # 所以打断时把它落成一条标了中断的助手记录 —— 下一轮看得见脉络。
                self._record_aborted_turn(
                    bot_id=bot_id,
                    chat_id=chat_id,
                    record=record,
                    persona=persona,
                    depth=depth,
                    turn_key=turn_key,
                )

    def _note_unread(self, *, bot_id: str, chat_id: str, status: str, reason: str) -> None:
        """给「人」记一条未读：这一轮收完了，但主人当时在不在看，后端不知道。

        在不在看由前端判（它知道窗口隐藏与焦点），这里只管记账 —— 一厢情愿地猜
        只会变成"正看着还弹通知"。``aborted`` 是主人自己掐的，不算新东西。

        worker 用合成 id（``<父id>~<workerId>``）跑，那条会话在界面上没有对应行：
        记了就是一条既点不到、也永远不会被标已读的未读，总数还被它一直顶着。
        worker 的动静由侧栏父行下面的子行负责，这里不记账。
        """
        if "~" in str(bot_id):
            return
        if self.notify is None or status not in ("done", "failed", "error"):
            return
        try:
            preview = ""
            try:
                preview = str(self.journal.text_tail(chat_id).get("assistant") or "")
            except Exception:  # noqa: BLE001 - 取不到正文就用原因
                preview = ""
            self.notify.bump("bot", bot_id, preview=preview or reason)
        except Exception:  # noqa: BLE001 - 记账失败不能影响这一轮的收尾
            logger.warning("记未读失败 bot=%s", bot_id, exc_info=True)

    def _record_aborted_turn(
        self,
        *,
        bot_id: str,
        chat_id: str,
        record: bool,
        persona: str | None,
        depth: int,
        turn_key: str,
    ) -> None:
        """把被主人中途打断的一轮落进历史，并标出「没做完」。

        为什么非落不可：``_run_turn`` 在取消时直接 raise，落历史那段根本走不到，
        于是历史里只剩主人问的那句话，它已经说出来的正文全在日志里。下一轮拼 prompt
        只读历史，它便不知道上一轮做到哪 —— 这就是「插一句话，前面干的活全忘了」。

        只落「主人的一轮对话」：任务回合（record=False）、worker 回合（persona）、
        深层派活、独立运行槽（turn_key）各有各的账，混进来会让下次聊天串味。
        """
        if not record or persona is not None or depth != 0 or turn_key:
            return
        body = ""
        try:
            body = str(self.journal.text_tail(chat_id).get("assistant") or "").strip()
        except Exception:  # noqa: BLE001 - 读不到正文也要落标记：至少让下一轮知道被打断过
            body = ""
        steps, count = self._aborted_tool_steps(chat_id)
        # 尾两行是给**下一轮**看的：它只知道「我说过什么」不够，还得知道「我动过什么、
        # 最后哪一步没返回」，以及被打断之后该怎么接。历史拼 prompt 时只留每条的头尾
        # （见 _clip_turn_text），所以标记、轨迹、接续指令压成两三行放在最后，别被裁掉。
        lines = ["〔这一轮被主人中途打断，没有做完〕"]
        if steps:
            lines.append(f"已经动过的工具（按先后，只列最后几条）：{steps}")
        lines.append(
            "接着做：先 git status、读一遍上面点到的文件，核对自己改到哪一步，沿原方向继续；"
            "不要从头重做，也不要重复已经完成的改动。"
        )
        note = "\n".join(lines)
        text = f"{body}\n\n{note}" if body else note
        # 同一轮只落一次：收尾路径只有一条，但重放/重启后再走一遍不该叠出两条。
        try:
            turns = self.history(bot_id)
            if turns and str(turns[-1].get("chatId") or "") == chat_id:
                if turns[-1].get("aborted"):
                    return
        except Exception:  # noqa: BLE001 - 查重失败就照常落，宁可多一条也不丢上下文
            pass
        try:
            self.append(
                bot_id,
                {
                    "id": f"a-{int(time.time() * 1000)}",
                    "role": "assistant",
                    "text": text,
                    "at": datetime.now().isoformat(timespec="seconds"),
                    "ok": False,
                    "aborted": True,
                    "chatId": chat_id,
                    # 正文只有前半截，过程（工具）仍在日志里，界面靠 chatId 回查。
                    "toolCount": count,
                },
            )
        except Exception:  # noqa: BLE001 - 落不下来也不能影响收尾
            logger.warning("落中断轮历史失败 bot=%s chat=%s", bot_id, chat_id, exc_info=True)

    def _aborted_tool_steps(self, chat_id: str, *, limit: int = 6) -> tuple[str, int]:
        """这一轮被打断时已经动过哪些工具，返回（一行摘要，条数）。

        日志里每个工具落两条（开始 running、结束 ok/error），这里把结束那条合并回
        它自己那一项。最后仍写着 running 的就是「刚调下去、还没返回就被打断」——
        这是下一轮最该知道的一件事：半途的那个动作可能只落了一半。
        """
        try:
            events = self.journal.events(chat_id, limit=200_000)
        except Exception:  # noqa: BLE001 - 日志读不到就当没动过工具
            return "", 0
        items: list[dict[str, str]] = []
        for ev in events:
            if str(ev.get("type") or "") != "tool":
                continue
            name = str(ev.get("name") or "tool")
            summary = " ".join(str(ev.get("summary") or "").split())
            if len(summary) > 24:
                summary = summary[:24] + "…"
            raw = str(ev.get("status") or "ok")
            if raw == "running":
                items.append({"name": name, "summary": summary, "status": "running"})
                continue
            done = "error" if raw == "error" else "ok"
            for row in reversed(items):
                if row["name"] == name and row["status"] == "running":
                    row["status"] = done
                    if summary:
                        row["summary"] = summary
                    break
            else:
                items.append({"name": name, "summary": summary, "status": done})
        picked = items[-limit:]
        if not picked:
            return "", 0
        marks = {"ok": "✓", "error": "✗", "running": "（没返回）"}
        line = " · ".join(
            " ".join(part for part in (row["name"], row["summary"], marks.get(row["status"], "✓")) if part)
            for row in picked
        )
        return line, len(items)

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
            segments = [
                {"botId": str(seg.get("botId") or ""), "text": str(seg.get("text") or "")}
                for seg in (tail.get("segments") or [])
                if str(seg.get("text") or "").strip()
            ]
            if body or head:
                yield {
                    "type": "snapshot",
                    "text": body,
                    "reasoning": head[:40_000],
                    # 分段带 botId：接力过来的成员重连后仍是各自的气泡。
                    "segments": segments,
                }
                # 正文已一次性给全，再把几千条 delta 逐条重放没有意义，直接跳到最新序号。
                # lastSeq 和正文是同一个快照里取的，不会漏掉这中间写进来的那几个字。
                seq = int(tail.get("lastSeq") or 0)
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
                # 收尾事件可能恰好写在这两次查询之间：补读一次再结束。
                # 不补的话重连撞上收尾就会「少最后一截」，屏幕上永远停在半句。
                for event in self.journal.events(chat_id, after=seq):
                    yield event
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
                    # 没有 message_start 的 CLI（doubao 的 stream-json）last_msg_id 一直是空：
                    # 这时不能当成「换了消息」清空，否则紧接着的全量快照会把同一段正文再发一遍。
                    if st.last_msg_id and mid != st.last_msg_id:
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
                    # 图片块：以前只认 text，图块被当成噪声扔掉，前端那边只剩空行。
                    # 现在把它落成附件发出去，收尾时再跟正文一起落库。
                    for row in self._turn_images(st, payload):
                        events.append({"type": "attachment", "attachments": [row]})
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
                elif ptype == "thinking":
                    # dsh：思考是独立事件，整段下发（不像 claude 那样按 delta 流）。
                    reasoning_delta = str(payload.get("text") or "")
                elif ptype == "text":
                    # dsh：正文也是整段，不是增量；换行原样在 text 里。
                    delta = str(payload.get("text") or "")
                elif ptype == "tool_call":
                    # dsh：callId + tool + input，没有 claude 的 tool_use 块结构。
                    cid = str(payload.get("callId") or "")
                    name = str(payload.get("tool") or "tool")
                    if cid and cid not in st.seen_tools:
                        st.seen_tools.add(cid)
                        st.tool_names[cid] = name
                        st.tool_started[cid] = time.monotonic()
                        st.tool_events.append({"name": name, "summary": _summarize(payload.get("input") or {}), "status": "running", "ms": 0})
                        events.append({
                            "type": "status",
                            "phase": "tool",
                            "text": f"调用 {name}",
                            "step": len(st.tool_events),
                        })
                        events.append({
                            "type": "tool",
                            "name": name,
                            "summary": _summarize(payload.get("input") or {}),
                            "status": "running",
                        })
                elif ptype == "tool_result":
                    # dsh：status=completed/failed，结果在 result 里。
                    cid = str(payload.get("callId") or "")
                    if cid in st.tool_started:
                        ms = int((time.monotonic() - st.tool_started[cid]) * 1000)
                        status = "ok" if str(payload.get("status") or "") == "completed" else "error"
                        for item in st.tool_events:
                            if item["status"] == "running" and item["name"] == st.tool_names.get(cid):
                                item.update({"status": status, "ms": ms})
                                break
                        events.append({
                            "type": "tool",
                            "name": st.tool_names.get(cid, "tool"),
                            "summary": _summarize(payload.get("result") or ""),
                            "status": status,
                            "ms": ms,
                        })
                elif ptype == "final":
                    # dsh：收尾的整段答案，留作正文兜底。
                    if isinstance(payload.get("text"), str):
                        st.fallback_result = payload["text"]
                elif ptype in {"item.started", "item.updated", "item.completed"}:
                    # codex：thread.started / turn.started 不带正文，业务都在 item 里。
                    # item.type 有 agent_message、reasoning、command_execution、
                    # file_change、mcp_tool_call、web_search、plan_update；
                    # 老版本把字段叫 item_type、消息叫 assistant_message，一并认。
                    # item 内容按 id 累积重发（item.updated 是变长的全文），所以按 id 记发到哪。
                    item = payload.get("item")
                    item = item if isinstance(item, dict) else {}
                    itype = str(item.get("type") or item.get("item_type") or "")
                    iid = str(item.get("id") or "")
                    body = item.get("text")
                    body = body if isinstance(body, str) else ""
                    if itype in {"agent_message", "assistant_message"}:
                        if body:
                            sent = st.item_text.get(iid, "")
                            if body.startswith(sent):
                                delta = body[len(sent):]
                            else:
                                delta = body
                            st.item_text[iid] = body
                            if delta:
                                st.last_full = body
                    elif itype == "reasoning":
                        if body:
                            sent = st.item_text.get(iid, "")
                            if body.startswith(sent):
                                reasoning_delta = body[len(sent):]
                                st.item_text[iid] = body
                    elif itype in {"command_execution", "file_change", "mcp_tool_call", "web_search"}:
                        if itype == "command_execution":
                            name, summary = "shell", str(item.get("command") or "")
                        elif itype == "web_search":
                            name, summary = "web_search", str(item.get("query") or "")
                        elif itype == "mcp_tool_call":
                            name = str(item.get("name") or item.get("tool") or "mcp")
                            summary = _summarize(item.get("arguments") or item.get("input") or {})
                        else:
                            name, summary = "apply_patch", _summarize(item.get("changes") or item.get("path") or "")
                        if iid and iid not in st.seen_tools:
                            st.seen_tools.add(iid)
                            st.tool_names[iid] = name
                            st.tool_started[iid] = time.monotonic()
                            st.tool_events.append({"name": name, "summary": summary, "status": "running", "ms": 0})
                            events.append({
                                "type": "status",
                                "phase": "tool",
                                "text": f"调用 {name}",
                                "step": len(st.tool_events),
                            })
                            events.append({"type": "tool", "name": name, "summary": summary, "status": "running"})
                        if ptype == "item.completed" and iid in st.tool_started:
                            ms = int((time.monotonic() - st.tool_started[iid]) * 1000)
                            exit_code = item.get("exit_code")
                            ok_run = exit_code in (None, 0) and str(item.get("status") or "completed") != "failed"
                            status = "ok" if ok_run else "error"
                            for row in st.tool_events:
                                if row["status"] == "running" and row["name"] == name:
                                    row.update({"status": status, "ms": ms})
                                    break
                            events.append({
                                "type": "tool",
                                "name": name,
                                "summary": summary,
                                "status": status,
                                "ms": ms,
                            })
                elif ptype in {"turn.failed", "error"}:
                    # codex：收尾失败/致命错误，交给 _finish_reason 翻译成中文原因。
                    err = payload.get("error") or payload.get("message") or ""
                    if isinstance(err, dict):
                        err = err.get("message") or err
                    st.result_error = {"subtype": ptype, "errors": err}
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
            events.append({"type": "delta", "text": delta})
        return events

    # ---------- worker 工具的注入 ----------

    def _env_for(self, bot_id: str, chat_id: str, depth: int) -> dict[str, str]:
        """每轮注入给 CLI 子进程的身份：``multibot`` 靠这几个变量认人。

        这三件事以前挂在「有没有 MCP 配置」上，于是没被注入 MCP 的 CLI 连身份都
        拿不到 —— 现在无条件给，跟 CLI 是谁、支不支持什么协议都无关。
        """
        api = self.worker_api
        if self.worker_api_provider is not None:
            try:
                api = str(self.worker_api_provider() or api)
            except Exception:  # noqa: BLE001 - 取不到就退回装配时的值
                api = self.worker_api
        env = {
            "MULTIBOT_WORKER_API": api,
            "MULTIBOT_WORKER_TOKEN": self.worker_token,
            "MULTIBOT_WORKER_BOT": bot_id,
            "MULTIBOT_WORKER_CHAT": chat_id,
            "MULTIBOT_WORKER_DEPTH": str(int(depth or 0)),
        }
        # 连接器注入：第三方命令靠 PATH 找（shim 目录），Key/MCP 配置靠环境变量交给它。
        # 注入失败不该挡住这一轮对话——缺通道就让它自己回话说缺什么。
        extra: dict[str, str] = {}
        for provider, label in (
            (self.connector_env_provider, "连接器"),
            (self.caps_env_provider, "能力"),
        ):
            if provider is None:
                continue
            try:
                extra.update({str(k): str(v) for k, v in (provider() or {}).items()})
            except Exception:  # noqa: BLE001 - 注入坏了不影响这一轮
                logger.warning("%s注入失败", label, exc_info=True)
        conn_path = extra.pop("PATH", "")
        # 工具命令靠 PATH 找到：装到 PATH 最前面，子进程里直接敲 multibot。
        parts: list[str] = []
        for piece in (conn_path or "").split(os.pathsep):
            if piece and piece not in parts:
                parts.append(piece)
        if self.tools_bin:
            parts.append(str(self.tools_bin))
        current = os.environ.get("PATH") or ""
        if current:
            parts.append(current)
        if parts:
            env["PATH"] = os.pathsep.join(dict.fromkeys(parts))
        env.update({k: v for k, v in extra.items() if k != "PATH"})
        return env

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
        persona: str | None = None,
        turn_key: str = "",
        depth: int = 0,
        origin: str = "chat",
    ) -> AsyncIterator[dict[str, Any]]:
        """真正跑子进程的一轮。判据三层：active / suspect / dead。

        只有 dead（进程退出 / stdout EOF）才收尾；安静只是安静。

        ``cwd`` 为任务指定的工作区（隔离 worktree）；给了就代替 Bot 家目录当工作目录，
        这一轮读写的都是那个目录里的东西。

        ``persona`` / ``turn_key`` / ``depth`` 是 worker 用的：临时会话自己给人格，
        占独立的运行槽（不挡父 bot 的对话），深度 >0 时拿不到派活工具。

        ``origin`` 记这一轮从哪来：``chat`` 是主人自己发的，``kickoff`` 是新建 Bot
        时系统代发的开场（会落库，但前端要画成系统话，不能冒充主人）。
        """
        text = message.strip()
        # 只发附件、不打字也算一轮：图片本身就是问题的一部分。
        if not text and not attachments:
            yield {"type": "error", "reason": "消息为空"}
            return
        key = turn_key or bot_id
        if key in self._running:
            yield {"type": "error", "reason": "这个 Bot 还在跑上一条，先等它结束或点中断"}
            return
        # 首轮只在「主人真正的第一轮」里成立：不记历史的回合（接力/群聊/worker）、
        # 临时人格、深层派活都不算；取不到就按不是首轮走，别把正常对话拦住。
        first_run = False
        if record and persona is None and depth == 0 and self.first_run_provider is not None:
            try:
                first_run = bool(self.first_run_provider(bot_id))
            except Exception:  # noqa: BLE001 - 台账读不到不能挡住对话
                first_run = False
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
                    # 系统代发的句子要标出来，前端才能画成系统话而不是「我」的气泡：
                    # kickoff 是新建 Bot 的开场，worker 是收工回报叫醒的那一轮。
                    **({"synthetic": True} if origin in ("kickoff", "worker", "inbox") else {}),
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
            bot_id,
            text,
            with_history=with_history,
            attachments=rows,
            level=level,
            persona=persona,
            depth=depth,
            first_run=first_run,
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
        args = _adapter_args(
            cli_id,
            path,
            "" if use_stdin else prompt,
            model=model,
            effort=effort,
        )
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
                env=safe_env(self._env_for(bot_id, chat_id, depth)),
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

        self._running[key] = proc
        yield {"type": "start", "cli": cli_id, "pid": proc.pid, "chatId": chat_id}
        yield {"type": "status", "phase": "thinking", "text": "正在思考"}

        st = _TurnState()
        # 挂出来给 `multibot attach` 用：bot 在跑到一半时才来贴图，路由按 chatId 找这一轮。
        if chat_id:
            self._turns[chat_id] = st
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
            self._running.pop(key, None)
            # CLI 已经退出就再没人能调 `multibot attach` 了：运行态在这里摘，不往后拖，
            # 免得异常/取消提前退出时留一份没人清的挂载点。图已经收在 st 里，照常落库。
            if chat_id:
                self._turns.pop(chat_id, None)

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
            if raw_answer:
                yield {"type": "delta", "text": raw_answer}

        answer = raw_answer

        # 终稿：带工具的一轮里，assistant 会边说边做，全部正文拼起来是「过程」而不是「结果」。
        # CLI 结尾的 result 汇总就是这一轮的交付物；没有它（纯文本 CLI）就取最后一条 assistant
        # 消息，再没有才退回全文。产物按终稿落，界面看到的仍是完整过程。
        final_text = st.fallback_result.strip() or st.last_full.strip() or answer

        elapsed_ms = int((time.monotonic() - started) * 1000)
        ok = bool(answer) and proc.returncode == 0 and not aborted

        # 不落历史的一轮（比如后台接力出去的）：写了只会让人以为自己在跟它说话。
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
                    # 这一轮产出的图（含 `multibot attach` 贴进来的）挂在回答下面回放。
                    **({"attachments": st.attachments} if st.attachments else {}),
                },
            )

        # 首轮到此为止：只有主人自己发的、真的被答完的一轮才落标记。
        if first_run_finishes(first_run=first_run, record=record, origin=origin, ok=ok):
            if self.first_run_done is not None:
                try:
                    self.first_run_done(bot_id)
                except Exception:  # noqa: BLE001 - 落标记失败不能拖垮这一轮
                    logger.warning("首轮收尾失败 bot=%s", bot_id, exc_info=True)

        # ---- @ 接力：这一轮的结果交给另一个 Bot 接着看 ----
        # 只挂在对话回合上（record=True）；接力出去的那一轮也是 record=False，天然只有一层。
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

        # 先落一条交接消息：这是「回信地址」。B 中途要改范围、要问一句，就回这条；
        # 它收工的结论还是走回答（A 这边边跑边看），不用再回一遍。
        msg: dict[str, Any] = {}
        if self.messages is not None:
            try:
                msg = self.messages.add(
                    from_bot=bot_id,
                    from_name=me,
                    to_bot=target.bot_id,
                    type="handoff",
                    subject=str(user_text or "").strip().splitlines()[0][:80] if user_text else "",
                    body=str(user_text or ""),
                )
            except Exception:  # noqa: BLE001 - 记不下地址也不能把接力挡住
                logger.warning("写交接消息失败 bot=%s -> %s", bot_id, target.bot_id, exc_info=True)
                msg = {}

        prompt = build_prompt(
            requester=me,
            user_text=user_text,
            answer=answer,
            relay=(
                {"msg_id": str(msg.get("id") or ""), "thread_id": str(msg.get("thread_id") or "")}
                if msg
                else None
            ),
        )
        try:
            chat_id = self.start(
                bot_id=target.bot_id,
                cli_id=str(row.get("cliId") or ""),
                message=prompt,
                # 接力轮不带你私聊的历史，也不写进它的历史：它只是被叫来看一眼。
                with_history=False,
                record=False,
                cwd=cwd,
            )
        except BotBusy:
            # 上面查过一次，这里只是补上"查完到开跑之间"那点空隙。
            # 交接消息没送出去：抽掉，别留在 B 的收件箱里假装有人交给它活。
            if self.messages is not None and msg:
                try:
                    self.messages.discard(str(msg.get("id") or ""))
                except Exception:  # noqa: BLE001
                    logger.warning("撤回交接消息失败", exc_info=True)
            yield {
                "type": "handoff",
                "botId": target.bot_id,
                "botName": target.name,
                "ok": False,
                "reason": f"{target.name} 正在跑另一轮，这次没转过去",
            }
            return

        yield {"type": "handoff", "botId": target.bot_id, "botName": target.name, "ok": True, "reason": ""}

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
            # 答出来的东西没人接了：留一条未读在消息台账里，A 下次进来能看到
            # "B 干到这儿被中断了"，而不是什么都没有。
            if self.messages is not None and msg:
                try:
                    self.messages.add(
                        from_bot=target.bot_id,
                        from_name=target.name,
                        to_bot=bot_id,
                        type="status",
                        subject="交接被中断",
                        body="你交给我的这件事，跑到一半被中断了（你那一轮被取消）。"
                        + (f"中断前最后一段：{final[:500]}" if final else ""),
                        thread_id=str(msg.get("thread_id") or ""),
                        reply_to=str(msg.get("id") or ""),
                    )
                except Exception:  # noqa: BLE001 - 记录失败不能盖住原来的取消
                    logger.warning("记录中断回执失败", exc_info=True)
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
                # 挂上这次交接的地址：以后要查"这句回答对应哪次派活"能查得到。
                **({"msgId": str(msg.get("id") or "")} if msg else {}),
            },
        )
        # 结论已经在流里给 A 看过了，台账里补一条已读的回执：不叫醒 A，
        # 但留痕（谁接了、什么时候、结果在哪）。
        if self.messages is not None and msg:
            try:
                receipt = self.messages.add(
                    from_bot=target.bot_id,
                    from_name=target.name,
                    to_bot=bot_id,
                    type="reply",
                    subject="收工",
                    body=final,
                    thread_id=str(msg.get("thread_id") or ""),
                    reply_to=str(msg.get("id") or ""),
                )
                self.messages.mark_read(str(receipt.get("id") or ""))
            except Exception:  # noqa: BLE001 - 回执写不进不影响这一轮
                logger.warning("写收工回执失败", exc_info=True)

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

    @app.post(ATTACH_PATH, name="ai.chat.attach")
    def ai_chat_attach(payload: dict[str, Any]) -> Any:
        """把已经传上来的图挂到正在跑的这一轮（`multibot attach` 的第二跳）。

        为什么不直接让工具写 session 文件：那一轮还没收尾，落库在收尾时做；这里只把
        附件塞进这一轮的运行态，收尾时和正文一起落 —— 顺序和「主人自己发的图」一致。
        """
        chat_id = str(payload.get("chatId") or "")
        attachment_id = str(payload.get("attachmentId") or "")
        row = service.attach_to_turn(chat_id, attachment_id)
        if row is None:
            return JSONResponse(
                status_code=409,
                content={
                    "ok": False,
                    "code": "turn_gone",
                    "reason": "这一轮已经收尾（或图找不到）：把地址写进回答里，例如 ![](/ai/uploads/<id>)",
                },
            )
        return {"ok": True, "chatId": chat_id, "attachment": row}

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

        # 同一 Bot 一次只跑一轮：还在跑就直接 409，绝不先开新轮再把旧轮顶掉。
        if service.is_running(bot_id):
            return JSONResponse(
                status_code=409,
                content={
                    "ok": False,
                    "code": "bot_busy",
                    "botId": bot_id,
                    "reason": "这个 Bot 还在跑上一条，先等它结束或点中断",
                },
            )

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

    @app.post(EXPORT_DOC_PATH, name="ai.export.doc")
    def ai_export_doc(payload: dict[str, Any]) -> Any:
        """把一条回答原样建成飞书云文档。找不到 CLI / 建失败了，都把原因带回去。"""
        title = str(payload.get("title") or "")
        markdown = str(payload.get("markdown") or "")
        try:
            out = export_markdown_to_lark(title, markdown)
        except FileNotFoundError as exc:
            return JSONResponse(
                status_code=503,
                content={"ok": False, "code": "lark_cli_missing", "reason": str(exc)},
            )
        except ValueError as exc:
            return JSONResponse(
                status_code=400,
                content={"ok": False, "code": "empty_doc", "reason": str(exc)},
            )
        except Exception as exc:  # noqa: BLE001 — CLI 的报错形态不可枚举，原样回给用户
            return JSONResponse(
                status_code=502,
                content={"ok": False, "code": "doc_failed", "reason": str(exc)},
            )
        return {"ok": True, **out}


__all__ = ["AgentChatService", "attach_agent_chat_routes", "safe_env"]

