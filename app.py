"""多 Bot 协作系统 · 最小可用版 + 任务层。

一个进程做完四件事：托管前端、管 Bot、跑对话、跑任务（含 Bot 之间的派活）。

启动：
    py -3.12 app.py            # 默认 http://127.0.0.1:8790
    py -3.12 app.py --port 9000
"""

from __future__ import annotations

import argparse
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles

# 冻结成 exe 后资源在 PyInstaller 的解包目录（sys._MEIPASS）里；
# 数据目录必须可写，由外层壳（Tauri）用 MULTIBOT_DATA 指到用户目录，
# 不传就退回程序目录旁边，源码直跑时行为完全不变。
ROOT = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
DATA = Path(os.environ.get("MULTIBOT_DATA") or (ROOT / "data"))
WEB = ROOT / "web"

from core.agent_bots import AgentBotStore, attach_bot_routes  # noqa: E402
from core.agent_chat import AgentChatService, attach_agent_chat_routes  # noqa: E402
from core.agent_cli import AgentCliScanner, attach_agent_cli_routes  # noqa: E402
from core.agent_groups import (  # noqa: E402
    GroupChatService,
    GroupStore,
    attach_group_routes,
)
from core.agent_options import attach_agent_options_routes  # noqa: E402
from core.capabilities import CapabilityStore, attach_capability_routes  # noqa: E402
from core.cli_install import InstallManager, attach_cli_install_routes  # noqa: E402
from core.tasks import TaskActionSink, attach_task_routes  # noqa: E402
from core.cap_actions import CapActionSink, CombinedActionSink  # noqa: E402
from core.tasks.events import EventStore  # noqa: E402
from core.tasks.scheduler import TaskScheduler  # noqa: E402
from core.tasks.store import TaskStore  # noqa: E402


def build_app() -> FastAPI:
    state = DATA / "state"
    state.mkdir(parents=True, exist_ok=True)
    # 家目录根：默认放在项目内 data/home，可用 MULTIBOT_HOME 换到别处。
    home_base = Path(os.environ.get("MULTIBOT_HOME") or (DATA / "home"))

    scanner = AgentCliScanner()
    installs = InstallManager()
    bot_store = AgentBotStore(state / "bots.json", home_base=home_base)
    bot_store.ensure_all_homes()

    task_store = TaskStore(DATA / "tasks.db", artifact_root=DATA / "artifacts")
    events = EventStore(task_store)
    task_sink = TaskActionSink(store=task_store, events=events, bots=bot_store)

    # 能力宿主：程序里不写任何具体能力，装什么全看 extras/ 与商店清单。
    capabilities = CapabilityStore(DATA, home_of=bot_store.home_of, bot_of=bot_store.get)
    for row in bot_store.list():
        capabilities._sync_links(str(row.get("id") or ""))

    cap_sink = CapActionSink(
        store=capabilities,
        task_store=task_store,
        events=events,
        bots=bot_store,
    )
    action_sink = CombinedActionSink(cap_sink, task_sink)

    def _role_of(bot_id: str) -> str:
        """角色只有一份真相：家目录里的 SOUL.md；家还没建时退回配置里的 task。"""
        home = bot_store.home_of(bot_id)
        if home is not None:
            soul_path = home / "SOUL.md"
            if soul_path.is_file():
                return soul_path.read_text(encoding="utf-8").strip()
        return str((bot_store.get(bot_id) or {}).get("task") or "")

    def _cap_context(bot_id: str) -> str:
        """只给本 bot 已启用能力的 id / 用途，供动作块带上正确 capId。"""
        try:
            enabled = [r for r in capabilities.bot_caps(bot_id) if r.get("enabled")]
        except Exception:  # noqa: BLE001 - 采不到就不带这段
            return ""
        if not enabled:
            return ""
        lines = ["已启用能力："]
        for row in enabled:
            lines.append(f"- {row['id']}：{row.get('summary') or row.get('name')}")
        lines.append("需要时直接发 cap.run 派活；缺依赖或缺模型就直接回话引导去装。")
        return "\n".join(lines)

    chat = AgentChatService(
        ROOT,
        state / "sessions.json",
        scanner=scanner,
        context_provider=_cap_context,
        role_provider=_role_of,
        home_resolver=bot_store.home_of,
        level_provider=bot_store.level,
        action_sink=action_sink,
        # 对话里的 @ 接力要用到"还有哪些 Bot 能干活"（enabled + 已绑 CLI）。
        bot_provider=bot_store.list,
    )

    scheduler = TaskScheduler(store=task_store, events=events, bots=bot_store, chat=chat)
    cap_sink.scheduler = scheduler

    # 群聊：几个 Bot + 一段共用对话。发言顺序、上下文裁剪都在 GroupChatService 里。
    groups = GroupChatService(
        chat=chat,
        store=GroupStore(state / "groups.json"),
        bots=bot_store.list,
        home_resolver=bot_store.home_of,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        # 启动自愈：上次进程留下的 running 步回 pending、残留 lease 清掉。
        recovered = scheduler.recover()
        if any(recovered.values()):
            print(f"任务恢复：{recovered}")
        scheduler.start()
        try:
            yield
        finally:
            await scheduler.stop()
            task_store.close()

    app = FastAPI(
        title="多 Bot 协作系统",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    def _running() -> list[str]:
        return [str(b["id"]) for b in bot_store.list() if chat.is_running(str(b["id"]))]

    attach_agent_cli_routes(app, scanner=scanner, manager=installs)
    attach_cli_install_routes(app, manager=installs, found_ids=lambda: set(scanner.known_ids()))
    attach_bot_routes(app, store=bot_store, running=_running)
    attach_agent_options_routes(app, bot_store=bot_store)
    attach_agent_chat_routes(app, service=chat, bot_store=bot_store)
    attach_group_routes(app, service=groups, bot_store=bot_store)
    attach_task_routes(app, store=task_store, events=events, scheduler=scheduler, bots=bot_store)
    attach_capability_routes(app, store=capabilities, bot_store=bot_store)

    @app.get("/healthz", name="healthz")
    def healthz() -> dict[str, object]:
        return {
            "ok": True,
            "bots": len(bot_store.list()),
            "tasks": task_store.counts(),
        }

    app.mount("/web", StaticFiles(directory=str(WEB)), name="web")

    @app.middleware("http")
    async def no_cache_frontend(request, call_next):
        """前端文件必须每次回源校验。

        本机进程天天改前端，StaticFiles 只给 ETag/Last-Modified，浏览器按启发式
        缓存把旧 css/js 一直用到"看起来没变化"——改完样式刷新还是老样子，全是这坑。
        """
        response = await call_next(request)
        path = request.url.path
        if path == "/" or path.startswith("/web/"):
            response.headers["Cache-Control"] = "no-cache, must-revalidate"
        return response

    @app.get("/", include_in_schema=False)
    def index() -> HTMLResponse:
        """首页：把 css/js 的引用换成带时间戳的地址。

        浏览器对 css 的缓存比 js 还顽固，本地来回改样式时"刷新看不到变化"全是它。
        地址里带上文件修改时间，改一次就换一个 URL，不可能再命中旧缓存。
        """
        html = (WEB / "index.html").read_text(encoding="utf-8")
        for asset in ("style.css", "app.js"):
            path = WEB / asset
            if path.is_file():
                stamp = int(path.stat().st_mtime)
                html = html.replace(f"/web/{asset}", f"/web/{asset}?v={stamp}")
        return HTMLResponse(html, headers={"Cache-Control": "no-store"})

    return app


app = build_app()


def main() -> None:
    # 以 windowed 方式打包（console=False）时没有 stdout/stderr，
    # 任何 print / uvicorn 日志都会直接抛异常。兜到数据目录下的日志文件：
    # 既不会崩，出问题时也有地方查。
    log_dir = DATA / "logs"
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        _log = open(log_dir / "backend.log", "a", encoding="utf-8", buffering=1)
    except OSError:
        _log = open(os.devnull, "w", encoding="utf-8")
    for _name in ("stdout", "stderr"):
        if getattr(sys, _name, None) is None:
            setattr(sys, _name, _log)

    parser = argparse.ArgumentParser(description="多 Bot 协作系统")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8790)
    args = parser.parse_args()

    import uvicorn

    print(f"多 Bot 协作系统 → http://{args.host}:{args.port}")
    print(f"Bot 家目录根：{os.environ.get('MULTIBOT_HOME') or (DATA / 'home')}")
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()