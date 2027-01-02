"""多 Bot 协作系统 · 最小可用版。

一个进程做完三件事：托管前端、管 Bot、跑对话（含 Bot 之间的 @ 接力）。

启动：
    py -3.12 app.py            # 默认 http://127.0.0.1:8790
    py -3.12 app.py --port 9000
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles

# 冻结成 exe 后资源在 PyInstaller 的解包目录（sys._MEIPASS）里；
# 数据目录必须可写，由外层壳（Tauri）用 MULTIBOT_DATA 指到用户目录，
# 不传就退回程序目录旁边，源码直跑时行为完全不变。
ROOT = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
DATA = Path(os.environ.get("MULTIBOT_DATA") or (ROOT / "data"))
WEB = ROOT / "web"
# 资产库根：库不是缓存，是这台机器上所有素材的家——一个普通文件夹，能整体拷走、能放 NAS。
# 目录树按画板那张（产品资产 / 形象资产 / 知识库），系统自己再加两块：成片（产物落点）、_sys（账本）。
# 默认挑数据盘（有 D 用 D、再 E），都没有才退回数据目录；换位置用 MULTIBOT_LIBRARY。
def _default_library() -> Path:
    for letter in ("D", "E"):
        drive = Path(f"{letter}:\\")
        try:
            if drive.exists():
                return drive / "MultiBot资产库"
        except OSError:
            continue
    return DATA / "资产库"


LIBRARY = Path(os.environ.get("MULTIBOT_LIBRARY") or _default_library())
os.environ.setdefault("MULTIBOT_LIBRARY", str(LIBRARY))
# 产物落点：库里唯一的成片/素材出口，不许再散在 bot 家目录。
MEDIA = LIBRARY / "成片"

from core.agent_bots import AgentBotStore, attach_bot_routes  # noqa: E402
from core.winquiet import install as install_winquiet  # noqa: E402

# 最先做的一件事：之后所有子进程（装连接器、喂 CLI、消费飞书事件）都不再弹黑框。
install_winquiet()

from core.auth import AuthService, attach_auth_routes, install_auth_gate  # noqa: E402
from core.approvals import ApprovalStore, attach_approval_routes  # noqa: E402
from core.agent_chat import (  # noqa: E402
    FIRST_RUN_KICKOFF,
    AgentChatService,
    BotBusy,
    attach_agent_chat_routes,
)
from core.agent_cli import AgentCliScanner, attach_agent_cli_routes  # noqa: E402
from core.agent_options import attach_agent_options_routes  # noqa: E402
from core.assets import (  # noqa: E402
    AssetsStore,
    attach_asset_routes,
    ensure_library_tree,
)
from core.capabilities import CapabilityStore, attach_capability_routes  # noqa: E402
from core.connectors import ConnectorStore, attach_connector_routes, open_url  # noqa: E402
from core.crews import CrewStore, attach_crew_routes  # noqa: E402
from core.cli_install import InstallManager, attach_cli_install_routes  # noqa: E402
from core.lark_channel import LarkChannel, attach_lark_routes  # noqa: E402
from core.messages import MessageStore, attach_message_routes  # noqa: E402
from core.notify import NotifyStore, attach_notify_routes  # noqa: E402
from core.studio import StudioStore, attach_studio_routes  # noqa: E402
from core.workers import WorkerRuntime  # noqa: E402
from core.workers.routes import attach_worker_routes  # noqa: E402

logger = logging.getLogger(__name__)


def build_app() -> FastAPI:
    state = DATA / "state"
    state.mkdir(parents=True, exist_ok=True)
    # 家目录根：默认放在项目内 data/home，可用 MULTIBOT_HOME 换到别处。
    home_base = Path(os.environ.get("MULTIBOT_HOME") or (DATA / "home"))
    # 库树先建出来：第一次启动就把三个分支 + 成片 + _sys 摆好，所有人照这一份写。
    ensure_library_tree(LIBRARY)
    MEDIA.mkdir(parents=True, exist_ok=True)
    # 资产库规范：Bot 判断"什么素材放哪、怎么收"的唯一说明。放数据目录（可改、可热更），
    # 第一次启动从随包的那份铺过去；铺不上就退到随包那份的绝对路径，反正得有东西给它读。
    spec = Path(os.environ.get("MULTIBOT_ASSET_SPEC") or (DATA / "资产库规范.md"))
    seed = ROOT / "docs" / "资产库规范.md"
    if not spec.is_file() and seed.is_file():
        try:
            spec.parent.mkdir(parents=True, exist_ok=True)
            spec.write_text(seed.read_text(encoding="utf-8"), encoding="utf-8")
        except OSError:
            logger.warning("铺资产库规范失败", exc_info=True)
    if not spec.is_file() and seed.is_file():
        spec = seed
    os.environ["MULTIBOT_ASSET_SPEC"] = str(spec) if spec.is_file() else ""

    scanner = AgentCliScanner()
    installs = InstallManager()
    bot_store = AgentBotStore(state / "bots.json", home_base=home_base)
    bot_store.ensure_all_homes()

    # 能力宿主：程序里不写任何具体能力，装什么全看 extras/ 与商店清单。
    capabilities = CapabilityStore(DATA)

    # 旧版按 Bot 建的 skill 链接：启动时清一次，之后不再产生。
    homes = [h for h in (bot_store.home_of(str(r.get("id") or "")) for r in bot_store.list()) if h]
    gone = capabilities.prune_legacy_links(homes)
    if gone:
        logger.info("清掉旧版按 Bot 建的能力链接 %s 条", gone)

    # 连接器：把外部程序接成一条能跑的命令。包里不放凭证，凭证进 vault。
    # 清单默认走远程热更；自建镜像或本地调试时用 MULTIBOT_CONNECTOR_CATALOG 指一份。
    connectors = ConnectorStore(
        DATA,
        project_root=ROOT,
        catalog_url=str(os.environ.get("MULTIBOT_CONNECTOR_CATALOG") or ""),
    )

    # 资产索引：底座里唯一一件"新东西"，而且是给所有插件用的地基。
    # 生产组要引用素材、审片要改状态、归因要回填表现、配方库要按表现排序，
    # 都查它一张表。做成插件就会各实现一套，最后互不相认。
    assets = AssetsStore(LIBRARY,
                         legacy_db=DATA / "assets" / "assets.db",
                         legacy_thumbs=DATA / "assets" / "thumbs")

    # 生产小组：预设包 + 一次铺出全部成员。宿主只认 preset.json，不认具体工位。
    # 传连接器进去只为「建完组问一句通道就绪没有」，缺件只提醒、不拦建组。
    crews = CrewStore(DATA, bots=bot_store, caps=capabilities, connectors=connectors,
                      project_root=ROOT, media_root=MEDIA)

    def _role_of(bot_id: str) -> str:
        """角色只有一份真相：家目录里的 SOUL.md；家还没建时退回配置里的 task。"""
        home = bot_store.home_of(bot_id)
        if home is not None:
            soul_path = home / "SOUL.md"
            if soul_path.is_file():
                return soul_path.read_text(encoding="utf-8").strip()
        return str((bot_store.get(bot_id) or {}).get("task") or "")

    def _cap_context(bot_id: str) -> str:
        """本机装了的能力：装一次，所有 Bot 都看得到。路径给绝对的，别让它按 cwd 猜。"""
        try:
            rows = capabilities.installed()
        except Exception:  # noqa: BLE001 - 采不到就不带这段
            return ""
        if not rows:
            return ""
        lines = ["已装能力（本机一份，所有 Bot 共用）："]
        for row in rows:
            f = capabilities.skill_file(row["id"])
            lines.append(f"- {row['id']}：{row.get('summary') or row.get('name')}｜{f or '（无说明书）'}")
        lines.append("要用先读那份 SKILL.md 再照它跑；要全文看 `multibot cap show --id <能力>`。"
                     "缺依赖或缺通道就直接回话引导去装。")
        return "\n".join(lines)

    chat = AgentChatService(
        ROOT,
        state / "sessions.json",
        scanner=scanner,
        context_provider=_cap_context,
        role_provider=_role_of,
        home_resolver=bot_store.home_of,
        level_provider=bot_store.level,
        # 对话里的 @ 接力要用到"还有哪些 Bot 能干活"（已绑 CLI）。
        bot_provider=bot_store.list,
        # 后台 worker 收工后的回报：在下一轮对话开头注入一次（见 WorkerRuntime.notice_text）。
        notice_provider=lambda bid: holder["workers"].notice_text(bid),
        # 首轮：新建 Bot 的开场与引导，主人第一条真消息答完就收。
        first_run_provider=lambda bid: bool((bot_store.get(bid) or {}).get("firstRun")),
        first_run_done=bot_store.end_first_run,
    )
    # chat 先建、runtime 后建（runtime 要 chat 才能起子进程），回报钩子用个壳转一手。
    holder: dict[str, Any] = {}

    workers = WorkerRuntime(
        chat=chat,
        bot_store=bot_store,
        project_root=ROOT,
        state_dir=state,
        max_running=int(os.environ.get("MULTIBOT_WORKERS_MAX") or 100),
        max_depth=1,
        default_verify=os.environ.get("MULTIBOT_WORKER_VERIFY") or "",
    )
    holder["workers"] = workers
    # bot 之间的消息台账（@ 接力的回信地址）。chat 靠它留地址、注入未读。
    messages = MessageStore(state / "messages.json")
    chat.messages = messages
    chat.inbox_provider = messages.inbox_text
    # 人这一侧的未读台账：哪个会话有新东西、几条。前端画红点、壳刷托盘都读它。
    notify = NotifyStore(
        state / "notify.json",
        name_of=lambda bid: str((bot_store.get(bid) or {}).get("name") or ""),
    )
    chat.notify = notify
    # 飞书内置通道：群/单聊消息 -> 某个 Bot 的一轮 -> 回帖。
    # 起的是 lark-cli 的事件总线长连接，不占飞书回调地址、不要公网入口。
    lark = LarkChannel(
        state,
        chat=chat,
        bots=bot_store.list,
        bot_of=bot_store.get,
        extra_bin_dir=DATA / "connectors" / "bin",
    )
    # 「连接」里那条飞书刚连上，这一次连接就顺手把对话入口接好：
    # 起事件消费 + 往他手机推「选一个 Bot」的卡片。用户不需要再记第二个入口。
    connectors.on_ready = lark.after_connector_ready
    # 上一个后端留下的 worker 都是孤儿：先杀进程树再收账，别让它们继续改文件。
    workers.startup_reconcile()
    # 把 multibot 命令写到状态目录，对话回合的 CLI 靠 PATH 找到它拿 spawn/reply 这批工具。
    # 连接器注入同一处交给它：已连接的第三方命令/Key/MCP 配置就是这么到 worker 手上的。
    chat.connector_env_provider = connectors.all_env
    chat.caps_env_provider = capabilities.all_env
    try:
        chat.tools_bin = workers.write_tool_shims()
        chat.worker_api = workers.api_base()
        chat.worker_api_provider = workers.api_base
        chat.worker_token = workers.token
    except OSError:
        logger.warning("写 multibot 命令失败，本版没有派活工具", exc_info=True)

    # 小组整组删：成员 Bot 一起删，它们名下的未读跟着抹（不然红点永远点不到）。
    crews.notify = notify
    # 同一件事的另一半：成员删了，它的会话历史也别留（在 sessions.json 里成残页）。
    crews.chat = chat

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        def _wake_idle_parents() -> None:
            """有货就把空着的 bot 叫醒接着干：worker 的回报/提问、别的 bot 留的话。

            两条通道共用这一次唤醒（一次一轮，别为了两段话把它叫起来两次）。

            三条边界：
            - 正在跑就不叫：那一轮开头本来就会把它们注入进 prompt，插进去只会打架；
            - 叫醒用的正是那段正文，所以在这里已经被取走，``_build_prompt``
              再取是空的，同一段不会说两遍；
            - 没绑 CLI / BotBusy 一律跳过，不能因为叫不醒就把内容丢了再叫一遍。
            - 进展（worker 的 note）不叫醒：``pending`` 只数完工回报和待答提问，
              一条"我还在干"不值得起一轮。
            """
            for bot in bot_store.list():
                bot_id = str(bot.get("id") or "")
                if not bot_id:
                    continue
                if not bot.get("cliId"):
                    continue
                try:
                    if chat.is_running(bot_id):
                        continue
                    has_notice = workers.pending(bot_id) > 0
                    has_inbox = messages.count_unread(bot_id) > 0
                    if not has_notice and not has_inbox:
                        continue
                    parts = []
                    if has_notice:
                        notice = workers.notice_text(bot_id)
                        if notice:
                            parts.append(notice)
                    if has_inbox:
                        inbox = messages.inbox_text(bot_id)
                        if inbox:
                            parts.append(inbox)
                    text = "\n\n".join(parts)
                    if not text:
                        continue
                    chat.start(
                        bot_id=bot_id,
                        cli_id=str(bot.get("cliId") or ""),
                        message=text,
                        origin="inbox" if has_inbox else "worker",
                    )
                except BotBusy:
                    continue
                except Exception:  # noqa: BLE001 - 叫不醒不能让轮询停掉
                    logger.warning("唤醒父 bot 失败 bot=%s", bot_id, exc_info=True)

        async def _sweep_loop() -> None:
            """worker 收工靠这里落账：不轮询就没人知道它已经干完了。

            ``sweep_once`` 有 git 落提交，扔线程；叫醒父 bot 要 ``chat.start``（要事件循环），
            所以必须回到这一层再做 —— 顺序就是「先落账，再叫人」。
            """
            while True:
                try:
                    await asyncio.to_thread(workers.sweep_once)
                    _wake_idle_parents()
                except Exception:  # noqa: BLE001 - 一轮失败不能让循环停掉
                    logger.warning("worker 收尾轮询失败", exc_info=True)
                await asyncio.sleep(3)

        sweeper = asyncio.ensure_future(_sweep_loop())
        # 派单是同步路由（跑在线程池里），那边没有 running loop，开轮时要用这个主循环。
        chat.bind_loop(asyncio.get_running_loop())
        # 飞书通道要拿到事件循环才能在消费线程里把消息排进协程。
        # 上次是开着的话，这里直接接着跑，不用人再去点一次。
        lark.bind_loop(asyncio.get_running_loop())
        if lark.enabled:
            lark.start()
        try:
            yield
        finally:
            sweeper.cancel()
            lark.stop()

    app = FastAPI(
        title="多 Bot 协作系统",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    def _running() -> list[str]:
        return [str(b["id"]) for b in bot_store.list() if chat.is_running(str(b["id"]))]

    async def _kickoff_first_run(bot: dict[str, Any]) -> None:
        """新建 Bot 的首轮开场：系统代发一句，跑在后台 task 里，不挡建 Bot 的响应。

        这一轮照常落库（前端刷新/切回来能接上），但用户轮带 ``synthetic``，
        前端画成系统话，不冒充主人说的话。
        """
        chat.start(
            bot_id=str(bot["id"]),
            cli_id=str(bot.get("cliId") or ""),
            message=FIRST_RUN_KICKOFF,
            record=True,
            origin="kickoff",
        )

    attach_agent_cli_routes(app, scanner=scanner, manager=installs)
    attach_cli_install_routes(app, manager=installs, found_ids=lambda: set(scanner.known_ids()))
    attach_bot_routes(
        app,
        store=bot_store,
        running=_running,
        on_created=_kickoff_first_run,
        on_removed=chat.clear,
    )
    attach_agent_options_routes(app, bot_store=bot_store)
    attach_agent_chat_routes(app, service=chat, bot_store=bot_store)
    attach_crew_routes(app, store=crews)
    attach_capability_routes(app, store=capabilities)
    attach_connector_routes(app, store=connectors)
    attach_worker_routes(app, runtime=workers)
    app.state.workers = workers
    # bot 之间的消息台账：@ 接力的回信地址。跟 sessions.json 分开存 ——
    # 会话历史是给模型看的话，消息是给调度看的台账。
    attach_message_routes(app, store=messages, bots=bot_store.list, token=workers.token)
    app.state.messages = messages
    attach_notify_routes(app, notify=notify)
    app.state.notify = notify
    attach_lark_routes(app, channel=lark)
    app.state.lark = lark
    attach_asset_routes(app, store=assets)
    app.state.assets = assets

    # 短剧创作台：剧集维度的业务层。真相落文件（成片\<品牌>\<产品>\剧情\<剧名>\），
    # 账本只记"有哪些剧、这一集是哪一版"；派单仍然由编导 Bot 往下发，这里不起子进程。
    # 配方从随包的 docs/recipes 铺到库根 _sys/recipes —— 换风格是换 JSON，不发版。
    studio = StudioStore(assets=assets, crews=crews, chat=chat, bots=bot_store,
                         seed_root=ROOT / "docs")
    attach_studio_routes(app, studio=studio)
    app.state.studio = studio

    # 人工确认：系统级通道，任何 Bot 都能弹一张等人点。业务副作用靠 hook 挂进来 ——
    # 短剧只是第一个接入方（studio 把闸门写进 state.json），通用层不认识剧本。
    approvals = ApprovalStore(state, chat=chat, bots=bot_store)
    approvals.register_hook("studio", studio.apply_gate)
    attach_approval_routes(app, store=approvals)
    app.state.approvals = approvals

    # 账号底座：登录 / 会话 / 验签都归它，云端地址不出后端。
    # state 目录放本机 device-id 和离线宽限账本（auth-cache.json）。
    auth = AuthService(state_dir=state)
    attach_auth_routes(app, auth)
    install_auth_gate(app, auth, worker_token=workers.token)

    @app.get("/ai/open", name="shell.open")
    def open_external(url: str = "") -> dict[str, object]:
        """把链接交给系统默认浏览器/邮件客户端。

        壳里的 WebView 没有「外部打开」权限，页面里的 <a target="_blank"> 点了没反应，
        所以页面统一把点击转到这里，由后端调操作系统打开。
        """
        if not url.lower().startswith(("http://", "https://", "mailto:")):
            return {"ok": False, "reason": "只放行 http / https / mailto"}
        return {"ok": open_url(url)}

    @app.get("/healthz", name="healthz")
    def healthz() -> dict[str, object]:
        return {
            "ok": True,
            "bots": len(bot_store.list()),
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
        for asset in ("style.css", "app.js", "notify.js", "studio.css", "studio.js"):
            path = WEB / asset
            if path.is_file():
                stamp = int(path.stat().st_mtime)
                html = html.replace(f"/web/{asset}", f"/web/{asset}?v={stamp}")
        return HTMLResponse(html, headers={"Cache-Control": "no-store"})

    return app


app: FastAPI | None = None


def _is_tool_call() -> bool:
    """这次启动是不是 `multibot` 命令借道进来跑一次工具。"""
    return sys.argv[1:2] == ["tools"]


# 工具形态：同一个 exe / 同一份代码，换入口。绝不能在这里 build_app ——
# 那会跑启动自愈，把正在跑的 worker 当孤儿全杀了。
if not _is_tool_call():
    app = build_app()


def main() -> None:
    # `multibot` 命令进来：app.py 只是被当成一个稳定的可执行入口（打包后没有 python
    # 解释器可用），这一支直接跑工具，不起服务、不构建 app、不动 worker 台账。
    if _is_tool_call():
        from core.tools import main as tools_main

        raise SystemExit(tools_main(sys.argv[2:]))

    global app
    if app is None:  # pragma: no cover - 只有异常路径会走到
        app = build_app()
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
    # MCP 子进程靠这个端口回连；换端口调试时不能还写死 8790。
    try:
        app.state.workers.bind_port(args.port)
    except Exception:  # noqa: BLE001 - 写不了就退回默认端口
        logger.warning("写 worker 回连端口失败", exc_info=True)

    import uvicorn

    print(f"多 Bot 协作系统 → http://{args.host}:{args.port}")
    print(f"Bot 家目录根：{os.environ.get('MULTIBOT_HOME') or (DATA / 'home')}")
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()