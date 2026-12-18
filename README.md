# 多 Bot 协作系统

一个本机进程：左栏管 Bot，右栏跟它说话。每个 Bot = 一个 CLI + 一个家目录（人格 / 契约 / 记忆）+ 一个授权档位。
对话里 @ 另一个 Bot 就能把这一轮接力过去，接力的那一轮只转一层。

## 跑起来

```powershell
cd E:\myworkspace\多bot协作系统
py -3.12 -m pip install -r requirements.txt
py -3.12 app.py
```

打开 http://127.0.0.1:8790

首次进来只有一个 Bot「助手」，还没绑 CLI：
点右侧「配置」→ 选一个本机已装的 CLI（`claude` / `codex` / `doubao` / `opencode` …）→ 保存，就能聊。

## 怎么用

选一个 Bot 直接说话，流式回字，历史自动回喂。想让另一个 Bot 接一手，就在话里 @ 它（"写好代码，@质检 审核"），它会接着这一轮的结论继续干。每个 Bot 的家目录里装了哪些能力，按那份 `SKILL.md` 自己跑。

## Bot 能派 worker

Bot 在对话里可以把一件具体的事派出去，让一个**临时会话**干完就收：

- 派活走本机 `multibot` 命令（`core/tools.py`）：每轮把命令目录加进子进程 PATH，
  任何能跑 shell 的 CLI 都拿得到，不挑 CLI（以前走 MCP，只有 claude / codebuddy 接得上）。
  身份靠环境变量注入，命令自己知道是谁、在哪一轮、第几层。
- worker 默认拿一个**独立 git 工作树**（`<repo>/../wt-<id>`，分支 `mb/<id>`），
  在里头改什么都不碰到主目录；收工时它的改动会被自动落成一个提交，
  所以 `multibot diff` 看得见、`multibot merge` 合得动。
- 合并归 bot：`multibot merge` 干净合上就直接提交；有冲突就把冲突块摆出来、
  主目录里留标记，bot 自己改文件、`git add`、`git commit` 收尾，或者 `merge-abort` 退回。
  给 `--verify` 命令的话会在提交前跑一遍，跑不过自动回滚。
- **深度一层**：worker 只拿得到 `note` / `ask` 两个子命令，后端也拒 `depth>=1` 的派活请求。
- worker 收工**自己回到父 bot**：结论存成回报，3 秒轮询发现父 bot 空着就替它开一轮
  （回报正文当这一轮的输入，前端画成系统话）；父 bot 正在跑就不打断，等它下一轮开头注入。
  所以「派完就收尾」是正常姿势，`multibot wait` 只留给「没有这个结果没法往下走」的场合（默认 60 秒）。
- **界面上看得见**：侧栏父 bot 行下面挂一排子行（状态点 + 名字 + 已跑多久，hover 出 ⏹），
  点在名字上就地展开这一截输出；父行右侧的箭头可以收起。数据走 `/ai/workers/gui/*`（本机同源，不要 token）。
- 并行上限默认 100（`MULTIBOT_WORKERS_MAX`，所有 bot 共享这一个名额池），满了直接拒并列出在跑的；
  后端重启时台账里还 `running` 的一律当孤儿，先杀进程树再落账。
- `multibot prune` 清过期工作区（**分支保留**）：只删目录，改动还在分支上。

## 目录

```
app.py              FastAPI 入口：托管前端 + 挂 AI 路由
core/               内核（与业务无关）
  agent_cli.py        12 种本机 Agent CLI 的探测与白名单
  agent_options.py    每家 CLI 支持的模型 / 推理强度
  agent_chat.py       一轮对话：子进程 + 流式解析 + 超时 / 中断 / 会话
  agent_bots.py       Bot 配置（JSON）
  bot_home.py         Bot 的家：SOUL.md / AGENTS.md / MEMORY.md
  chat_journal.py     一轮对话的日志（sqlite，刷新可续）
  capabilities.py     能力宿主：extras/ 与商店清单、装/卸、软链进 Bot 家
  handoff.py          对话里的 @ 接力
  tools.py            `multibot` 命令：bot / worker 的工具面（定义表 + 命令行）
  workers/            Bot 派 worker：台账、租约、工作树、合并
web/                前端（原生 HTML/CSS/JS，无构建步骤）
data/               运行时：state/ 配置与日志、home/ Bot 家目录、capabilities/
```

## Bot 的家在哪

`data/home/bots/<名字>-<id尾号>/`

- `SOUL.md`：人格，来自配置里的「角色」；建家时写一次，之后手改不会被覆盖
- `AGENTS.md` / `CLAUDE.md`：契约，程序生成
- `MEMORY.md`：记忆，Bot 自己追加
- `bot.json`：登记信息

目录名会跟着名字变，但家只按 id 认：改名字不换家，`SOUL.md` / `MEMORY.md` / `skills/` 都不动（目录名可能还留着旧名字）。
删 Bot 会把配置行、对话记录和整个家目录一起删掉；家里的 `skills/` 是指向公共 skill 的目录联接，删的时候只拆链接，不跟进去删目标。

## 授权两档

| 档位 | 含义 | 写进 prompt 的约束 |
|---|---|---|
| 只读 `read` | 只准看 | 不建/不改/不删文件，不改配置，不装依赖 |
| 执行 `act` | 可写可跑 | 动手前说清改什么，改完说清改了什么 |

档位是**软约束**（写进 prompt），不是系统级沙箱：CLI 子进程本身仍有完整权限。要做硬隔离得另外上容器或低权限账户。

## 没装的 CLI 可以一键装

左侧底部「管理」打开 CLI 面板：已装的列路径和版本，没装的列「一键安装」。

- 安装命令写死在 `core/cli_install.py` 的 `INSTALL_RECIPES` 里，前端只能传 CLI id 和方式 id，**不接受任何命令字符串**。
- 一个 CLI 有多种装法时（如 Claude 的 npm 包 / 官方脚本）面板上给一个方式下拉。
- 点下去后台线程执行，日志实时滚在面板里；成功后自动重扫，新 CLI 立刻出现在计数和 Bot 配置的下拉里。
- npm 一律用系统那份（`C:\Program Files\nodejs\npm.cmd` 这类），**跳过** PATH 里豆包运行时自带的 sandbox npm——用那份会把包装进沙箱目录，用户自己看不到。
- 同一 CLI 连点只跑一次；本机没装 Node.js 时面板顶部直接提示。

## 信息边界

这是个通用协作软件：Bot 不该把别处带回来的东西当成当前这件事的事实。三层约束：

1. **契约**（每个家目录的 `AGENTS.md`，程序生成）：工作范围就是自己的家目录，不许 `cd` 去别的项目；事实只来自本轮对话、家目录文件、主人贴给它的内容；自带的长期记忆里别的项目的情况不算本轮事实；缺资料就说缺什么。
2. **运行时说明**（每轮 prompt 里的 `[运行环境]`）：同一套边界再讲一遍，不押在「CLI 到底有没有读 AGENTS.md」上。

产物只取**终稿**：带工具的一轮里，Bot 会边说边做，正文拼起来是过程；CLI 结尾的 `result` 汇总才是交付物，没有就取最后一条 assistant 消息。界面上看到的仍是完整过程。

这几条都是**软约束**（写进 prompt / 契约），不是系统级沙箱：CLI 子进程本身仍有完整权限。要硬隔离得另外上容器或低权限账户。

## 已知边界

- 一个 Bot 同时只跑一轮；撞车的那一轮直接拒绝，不会打成故障。
- 单轮没有总时长上限（`MULTIBOT_MAX_RUN_SEC=0`）；连续 900 秒没有任何输出会被判为可疑并收尾，心跳间隔 20 秒。三个都可以用环境变量调。
- 附件上传端点已接通（`/ai/chat/upload`），但这一版界面上没放入口。

## 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/ai/bots` | Bot 列表 |
| POST | `/ai/bots` | 新建 / 修改（带 id 即改） |
| POST | `/ai/bots/toggle` | 启停 |
| POST | `/ai/bots/delete` | 删除配置 |
| GET | `/ai/cli` | 本机 CLI 探测（`POST /ai/cli/scan` 强制重扫；带 `missing` 表示可一键装的） |
| GET | `/ai/cli/missing` | 未安装但有一键安装方案的 CLI |
| POST | `/ai/cli/{cliId}/install` | 起安装任务（body 可带 `method`） |
| GET | `/ai/cli/install/{jobId}?tail=` | 安装进度与日志尾巴 |
| GET | `/ai/agent-options?botId=` | 该 Bot 的模型 / 强度 |
| POST | `/ai/chat` | 发一句，SSE 流回（`start/status/delta/tool/error/done`） |
| GET | `/ai/chat/stream?chatId=&after=` | 断线续订 |
| POST | `/ai/chat/abort` | 中断 |
| GET | `/ai/sessions?botId=` | 历史 |
| POST | `/ai/sessions/clear` | 清空 |
| GET/POST | `/ai/workers*` | worker 的派活 / 状态 / 输出 / 停 / 重派 / diff / merge / prune（要 `X-Worker-Token`） |
| GET | `/ai/workers/gui/board` | 侧栏子行的清单：在跑的 + 刚收工（不收 token，本机前端用） |
| GET | `/ai/workers/gui/{id}/tail?chars=` | 子行点开看的那一截正文 |
| POST | `/ai/workers/gui/{id}/halt` | 子行上那个 ⏹ |
| GET | `/healthz` | 存活 + Bot 数 |