# 多 Bot 协作系统

一个本机进程：左栏管 Bot，右栏对话或派任务。每个 Bot = 一个 CLI + 一个家目录（人格 / 契约 / 记忆）+ 一个授权档位。
任务层让 Bot 之间能互相派活，并且**按 Orca 那套跑**：一个任务可以拆成几个子任务并行做，每个子任务在自己的 git 隔离副本里干活，父任务等它们全部落定后自动汇总，缺决策就停下来问人、答完自动接着跑。

## 跑起来

```powershell
cd E:\myworkspace\多bot协作系统
py -3.12 -m pip install -r requirements.txt
py -3.12 app.py
```

打开 http://127.0.0.1:8790

首次进来只有一个 Bot「助手」，还没绑 CLI：
点右侧「配置」→ 选一个本机已装的 CLI（`claude` / `codex` / `doubao` / `opencode` …）→ 保存，就能聊。

## 两个页签

- **对话**：选一个 Bot 直接说话，流式回字，历史自动回喂。
- **任务**：右上「+ 新任务」派活在后台跑。卡片按父子缩进；点开看目标、步骤、结果，并能「完成 / 打回重做 / 取消 / 开跑」。右上角徽标是待复核数量，列表 4 秒自刷一次。地址栏 `#tasks` 可直接落在任务板。

## 目录

```
app.py              FastAPI 入口：托管前端 + 挂 AI 路由 + 启停任务调度器
core/               内核（与业务无关）
  agent_cli.py        12 种本机 Agent CLI 的探测与白名单
  agent_options.py    每家 CLI 支持的模型 / 推理强度
  agent_chat.py       一轮对话：子进程 + 流式解析 + 超时 / 中断 / 会话
  agent_bots.py       Bot 配置（JSON）
  bot_home.py         Bot 的家：SOUL.md / AGENTS.md / MEMORY.md
  chat_journal.py     一轮对话的日志（sqlite，刷新可续）
  tasks/
    store.py            任务库（sqlite）：任务 / 步骤 / 产物 / 事件 / 幂等表 / runs / 执行记录 / 消息 / 提问
    machine.py          状态机：queued → running → waiting / aggregating → review → done
    scheduler.py        调度：认领、并发、跑一回合、派活深度控制、等子任务、自动汇总、心跳
    worktree.py         隔离工作区：给子任务建 `wt-<任务号>` 目录 + `mb/<任务号>` 分支
    events.py           事件（task.created / task.delegated / step.done / task.done）
    __init__.py         路由 + task.spawn / task.ask 动作落地
  migrations/001_tasks.sql、002_dispatch.sql
web/                前端（原生 HTML/CSS/JS，无构建步骤）
data/               运行时：state/ 配置与日志、home/ Bot 家目录、tasks.db、artifacts/
```

## 任务层怎么跑

一个任务的生命周期：

```
queued ──调度器认领──▶ running ──┬─ 没子任务 ─────────────▶ review ──人点完成──▶ done
   ▲                             ├─ 有子任务没齐 ─▶ waiting ─┐
   │                             ├─ 子任务齐了没汇总 ─▶ aggregating ─┘（自动再跑一轮）
   └── 失败 / 打回 / 撞车退回 ────┴─ 有要人拍板的问题 ─▶ waiting（人答完自动回 queued）
```

- 调度器每 3 秒扫一次，只认领 `queued` 的任务；认领用乐观锁（`lease_owner` / `lease_until`），多进程也不会抢同一件活。
- 跑一回合就是把任务 prompt 交给这个 Bot 的 CLI，过程与对话完全同一条管道（同样的流式、同样的中断、同样落日志）。
- 默认同时最多 6 个执行位（`MULTIBOT_MAX_CONCURRENT`）；**同一个 Bot 一次只跑一轮**，撞车的那件退回队列等它空出来，不会打成故障。
- 每 15 秒写一次心跳（`worker_dispatches.heartbeat_at`），界面上的「心跳 N 秒前」就是它。
- 产物落 `data/artifacts/<前两位>/<sha256>.json`，库里只存 sha 和元信息。
- 每个任务每 24 小时最多跑 12 回合（`TURNS_PER_TASK_PER_DAY`），防止 Bot 自己把自己派死。

### 派活（task.spawn）

父任务在回答末尾另起一行写：

```
<<AI_ACTION>>{"action":"task.spawn","payload":{"title":"...","goal":"...","bot":"架构师","workspace":"E:/myworkspace/xxx","deps":["T-..."]}}<<END_ACTION>>
```

- `bot`：填名字或 id。
- `workspace`：可选。给了就给这个子任务建一个 git 隔离副本（见下节）；不填就继承父任务的。
- `deps`：可选。这些子任务没落定之前，它不会开跑。

调度器解析后建子任务：`parent_task_id` 指父、`depth + 1`、`created_by` 记成父任务的 Bot。
子任务同样进队列，由被指派 Bot 执行；同一父任务同一步骤的同一条派活只生一次（`effects` 幂等）。
深度上限 3 层，一个父任务最多 6 个子任务。

### 隔离工作区（worktree）

任务带 `workspace` 时，这一轮的工作目录不是 Bot 家目录，而是 `<仓库的上一级>/wt-<任务号>`：

- 用 `git worktree` 从那个仓库开一个新副本，分支 `mb/<任务号>`；同一任务重复派活会复用已有的目录和分支。
- Bot 在里面随便改，主仓库的 `main` 不受影响；它是真的 `cwd`，不是文案约束。
- 目录不是 git 仓库就直接拒绝派活（报「工作区必须是 git 仓库」），不能退化成"在原仓库里乱改"。
- 收工后可以在任务卡片上点「清理隔离目录」：只删目录，分支保留，合不合由人决定。

### 等齐、汇总

- 一回合跑完后，父任务看自己还有没有没落定的子任务：有就进 `waiting`，不发终稿。
- 子任务最后一件落定时，调度器把父任务的 `payload.aggregate` 置真、阶段推到 `aggregating`，**自动再排一轮汇总**：这一轮的 prompt 会带上每个子任务的状态与结论（每个子任务截 500 字，整段最多 2600 字）。
- 汇总轮要给出「整体做完没做完 / 每个子任务各自的结论 / 还剩什么 / 下一步要人做什么」，然后进 `review` 等人验收。
- 子任务没给结论时，prompt 里会明写「这个子任务没有给出结论，不要当成做完了」，避免空结论被当成完成。

### 缺决策就问人（task.ask）

```
<<AI_ACTION>>{"action":"task.ask","payload":{"question":"...","options":["A","B"]}}<<END_ACTION>>
```

- 建一条 pending 提问，任务停在 `waiting`，这一轮不再往下猜。
- 界面上任务卡片里有输入框，答完这一轮自动回 `queued` 继续跑，答复会作为「人的回答」进下一轮 prompt。
- 只在任务回合里能用；普通聊天里这么写会被拒绝，并提示直接把问题问人。

### 空输出不当成功

CLI 跑完却一个字都没吐（登录掉、额度用尽、上游限流、进程被杀都长这样）时，这一轮不算成功：
先退回队列重试一次，还空才标成 `provider_error` 等人看。否则父任务会拿着空结论去做汇总。

## Bot 的家在哪

`data/home/bots/<名字>-<id尾号>/`

- `SOUL.md`：人格，来自配置里的「角色」；建家时写一次，之后手改不会被覆盖
- `AGENTS.md` / `CLAUDE.md`：契约，程序生成
- `MEMORY.md`：记忆，Bot 自己追加
- `bot.json`：登记信息

删 Bot 只删配置行，家目录留着（里面是它的人格和记忆）。

## 授权两档

| 档位 | 含义 | 写进 prompt 的约束 |
|---|---|---|
| 只读 `read` | 只准看 | 不建/不改/不删文件，不改配置，不装依赖 |
| 执行 `act` | 可写可跑 | 动手前说清改什么，改完说清改了什么 |

档位是**软约束**（写进 prompt），不是系统级沙箱：CLI 子进程本身仍有完整权限。要做硬隔离得另外上容器或低权限账户。

档位只管**聊天**。任务回合一律按 `act` 跑——派活本来就是要动手，一个只读档的 Bot 接到"在工作区里建个文件"的活，只会在第一轮就问人「能不能写」，白跑一趟。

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
3. **任务 prompt**：开头多一行 `边界：只做这一件事……`，并明确「不要为了查证去翻本机其它项目目录」。

产物只取**终稿**：带工具的一轮里，Bot 会边说边做，正文拼起来是过程；CLI 结尾的 `result` 汇总才是交付物，没有就取最后一条 assistant 消息。界面上看到的仍是完整过程。

这几条都是**软约束**（写进 prompt / 契约），不是系统级沙箱：CLI 子进程本身仍有完整权限。要硬隔离得另外上容器或低权限账户。

## 已知边界

- 一个 Bot 同时只跑一轮，对话和任务共用这个名额；撞车的那件退回队列，不会打成故障。
- 单轮没有总时长上限（`MULTIBOT_MAX_RUN_SEC=0`）；连续 900 秒没有任何输出会被判为可疑并收尾，心跳间隔 20 秒。三个都可以用环境变量调。
- 任务只在 `queued` 时会被调度器拾取；`running` 里点「取消」会同时掐掉这一轮的 CLI 进程，不再让它跑完把产物写回来。进程重启时，卡在 `running` 的任务会被放回队列重跑。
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
| GET | `/ai/tasks` | 任务树 + 计数 |
| POST | `/ai/tasks` | 建任务（`botId` / `title` / `goal` / `workspace` / `autoRun`） |
| POST | `/ai/tasks/run` | 手动开跑（被卡住或已取消的先回队列） |
| POST | `/ai/tasks/finish` | 通过，进 `done` |
| POST | `/ai/tasks/send-back` | 打回，带意见回 `queued` |
| POST | `/ai/tasks/cancel` | 取消 |
| GET | `/ai/tasks/detail?taskId=` | 任务详情（步骤 / 产物 / 执行记录 / 消息 / 提问 / 完整 prompt） |
| GET | `/ai/tasks/messages?taskId=` | 消息流水（dispatch / worker_done / status / question） |
| POST | `/ai/tasks/answer` | 回答任务里的提问（`questionId` / `answer`），答完自动续跑 |
| POST | `/ai/tasks/worktree` | 清理某个任务的隔离目录（`taskId`） |
| GET | `/ai/tasks/artifact?sha=` | 读产物正文 |
| GET | `/healthz` | 存活 + 任务计数 |