# Agent 能力升级 · 改造方案

> 目标：让 Bot 从「只会对话」升级成「能操作这台电脑的 agent」。
> 用户说「我的电脑今天有点卡，帮我处理一下」，Bot 要能查进程、定位占用、结束进程、清临时文件——真正把事办了。
> 整机授权；唯独**安装/卸载软件**要弹窗确认。computer use（截图/键鼠）本轮不做。

---

## 0. 需求对齐记录（本方案的依据）

| 议题 | 决定 |
|---|---|
| 能力目标 | Bot 能处理 agent 能处理的事，重点是可操作本机（查状态、改文件、跑命令、管进程） |
| computer use | CLI 自带优先；经调研 Windows + `-p` 非交互下四款 CLI 均不可用 → **本轮不实现，另议** |
| 操作边界 | 整机授权；危险操作确认 |
| 危险操作范围 | 只拦「安装/卸载软件」这一类（npm/winget/pip/apt 等）。结束进程、删文件、联网一律放行 |
| 默认 cwd | 保留 Bot 家目录，但去掉契约里「不许 cd 到别处」的限制，允许整机操作 |
| 真确认方式 | **不装 SDK**，用 Claude CLI 原生 `--permission-prompt-tool` 桥接 |
| 交付形态 | 改的是项目源代码，会打包进 NSIS 安装包发给用户；体积敏感 |

---

## 1. 为什么是这套方案（关键论证）

### 1.1 需求本质是「释放 CLI 已有能力」，不是教 Bot 新技能

「电脑卡帮我处理」拆解后全是命令活：

| 子任务 | 实际动作 | 谁提供能力 |
|---|---|---|
| 找出什么在吃资源 | `Get-Process \| Sort-Object CPU -Descending` | CLI 内置 PowerShell 工具 |
| 结束卡死的进程 | `Stop-Process -Id <pid>` | 同上 |
| 清临时文件 / 查启动项 / 查磁盘 | 对应 PowerShell 命令 | 同上 |

四款 CLI（claude / codebuddy / doubao / codex）**全都有 Bash / PowerShell 工具**，能力现成。
现在 Bot 干不了，纯粹是三处人为锁死：

1. `bot_home.py` 的契约写「工作范围就是这个文件夹，不要 cd 到本机别的项目目录」
2. `agent_chat.py` 给 claude 拼了 `--permission-mode bypassPermissions`，看似全放，实则 `-p` 下没有审批通道
3. 即便命令跑了，也没有「安装软件」这类动作的确认闸门

所以本轮 = **拆锁 1 + 补闸门 3**。工具可视化（锁 2 相关）已有大半，只需增强渲染。

### 1.2 为什么不装 agent SDK

调研结论（本机 Claude CLI v2.1.334，`claude --help` 实测）：

```
--permission-mode <mode>   acceptEdits | auto | bypassPermissions | manual | dontAsk | plan
--permission-prompts <target>   "host"（交给 --permission-prompt-tool）| "none"（自动拒绝）
--permission-prompt-tool <name> 把权限请求转交给外部 MCP 工具
```

官方 headless 文档明确：`-p` 模式下需要批准的调用，可通过 `--permission-prompt-tool` 转交外部工具获批。

| 维度 | 方案 A：agent SDK `can_use_tool` | 方案 B（本方案）：CLI 原生参数 |
|---|---|---|
| 本机依赖 | Python SDK + mcp + cryptography 等 | 仅 Claude CLI 本身 |
| 打包体积 | +80~120 MB | **≈0** |
| 无控制台兼容 | 需实测（SDK 内部拉子进程） | 沿用现有子进程管道，已验证 |
| 改动面 | 换整套调用管道 | 加几个参数 + 一个 MCP 桥 |
| 真确认 | 支持 | 支持（该参数就是为此设计） |

**结论：方案 B 更适合打包分发。** 不装 SDK，不加体积，不动已稳定的流式管道。

### 1.3 computer use 为什么本轮不做

| CLI | CLI 原生 computer use | 限制 |
|---|---|---|
| Claude Code | 内置 `computer-use` MCP server | **仅 macOS 14+ 且必须交互式会话，`-p` 不可用**；仅 Pro/Max/Ultra，需 claude.ai 认证 |
| Codex CLI | 无（仅 ChatGPT 桌面 App） | — |
| 豆包 CLI | 无（桌面客户端才有） | — |
| CodeBuddy Code | 无 | — |

本机是 Windows + 中转站模型 + `-p` 非交互，恰好全部撞死。要在 Windows + 打包 + 非交互下做 GUI 控制，得自建截图/键鼠工具或接外部 MCP 驱动（如 Cua Driver），属于另一个量级工程，单列下一轮。

---

## 2. 总体架构

```
用户：「电脑卡了，帮我处理」
   │
   ▼
FastAPI POST /ai/chat
   │
   ▼
AgentChatService
   ├─ 组装 prompt：家目录人格 + 记忆 + 新契约（整机可用 / 禁止私自安装卸载）
   ├─ Claude CLI 参数：
   │    -p --input-format stream-json --output-format stream-json --verbose
   │    --permission-mode manual
   │    --permission-prompts host
   │    --permission-prompt-tool mcp__multibot-approval__ask
   │    --mcp-config <approval-mcp.json>
   └─ cwd = Bot 家目录（不变）
   │
   ▼
Claude 跑起来，先查进程、结束占用（manual 模式下只读/查询命令自动过）
   │
   ├─ 遇到「安装/卸载」类命令 → 调用 MCP 审批工具
   │      │
   │      ▼
   │   approval MCP server（stdio 子进程）
   │      ├─ 写 approvals 表（pending）
   │      └─ 挂起等待决定
   │      │
   │      ▼
   │   主后端 SSE 推 approval_request 事件 → 前端弹窗
   │      │
   │      ▼
   │   人点「允许 / 拒绝」→ POST /ai/chat/approval → 写回 approvals 表
   │      │
   │      ▼
   │   MCP server  poll 到决定 → 返回 allow/deny → CLI 继续/跳过
   │
   └─ 其它工具（查进程、结束进程、读写文件、联网）→ 自动放行
```

**关键设计**：MCP 审批工具内部先做判定——只有安装/卸载类命令才真正弹窗，其它需要审批的工具直接返回 allow。这样既有系统级闸门，又不会每跑一条命令都打扰人。

---

## 3. 逐文件改造清单

### 3.1 `core/bot_home.py` — 解除边界契约

**改 `_AGENTS_TEMPLATE` 的「边界」段**：

- 删掉：`工作范围就是这个文件夹：不要 cd 到本机别的项目目录，也不要读别的项目里的文件。`
- 换成大意：
  - 你可以操作这台电脑：读任意路径的文件、跑命令、管理进程、清理临时文件，用来真正解决问题。
  - 唯一禁止：**未经主人确认，不要安装或卸载任何软件**（npm/pip/winget/apt/choco 等包管理、运行安装包、改系统 PATH）。
  - 遇到需要安装/卸载才能继续的事，停下来告诉主人要装什么、为什么，等人确认。
  - 事实来源仍以本轮对话和明确给出的内容为准；不要因为「能读整机」就去翻无关隐私文件。

**不动**：`_SOUL_TEMPLATE`、`_MEMORY_HEADER`、`home_path`、skill 链接逻辑、cwd 设置。

### 3.2 `core/agent_chat.py` — Claude 参数 + 审批事件

**(a) `_adapter_args` 的 claude 分支**（约 338–352 行）：

把 `--permission-mode bypassPermissions` 改为：

```
--permission-mode manual
--permission-prompts host
--permission-prompt-tool mcp__multibot-approval__ask
--mcp-config <运行时生成的 approval-mcp.json 路径>
```

- `--mcp-config` 指向一个临时 JSON，内容声明 stdio MCP server：`command=py`, `args=[-3.12, <approval_mcp.py 路径>]`, `env` 里带 db 路径和本轮 chatId。
- 该文件每轮生成到 `data/state/` 下，用完可留（下轮覆盖）或删。
- 其它 CLI（codebuddy/doubao/codex/...）参数**不动**。

**(b) SSE 事件增加 `approval_request`**：

在 stream 解析里识别 MCP 审批工具抛出的请求，追加事件：

```json
{"type":"approval_request","id":"<requestId>","tool":"Bash",
 "command":"winget installFoo","reason":"安装/卸载软件","chatId":"..."}
```

由 approvals 表轮询/通知产生，走和现有 `tool` 事件同一条 journal → SSE 通道。

**(c) 危险判定函数 `is_install_uninstall(command)`**（新函数，纯字符串规则）：

匹配这些模式（大小写不敏感）：
- `npm install/uninstall/i/un/ci/add/remove`、`pnpm add/remove`、`yarn add/remove`
- `pip install/uninstall`、`pip3 install`、`python -m pip install`
- `winget install/uninstall/upgrade`、`msiexec /i /x`
- `apt install/remove/purge`、`apt-get install/remove`、`yum/dnf install/remove`、`brew install/uninstall`
- `choco install/uninstall`、`scoop install/uninstall`
- `dotnet tool install/uninstall`、`cargo install`、`go install`
- 直接执行 `.msi` / 安装包 `.exe`（如 `FooSetup.exe /S`）

不匹配 → 自动放行。规则集中在 `core/approval.py`（新文件），便于后续加规则。

### 3.3 `core/approval.py`（新文件）— 审批存储与判定

- SQLite 表 `approvals(request_id, chat_id, tool, command, reason, status[pending/allow/deny], created_at, decided_at)`，落在 `data/state/approvals.db`（复用 tasks.db 也行，独立更清晰）。
- 方法：`create()` / `decide(request_id, allow)` / `pending_of(chat_id)` / `wait(request_id, timeout)`。
- 危险判定 `is_install_uninstall()` 放这里。
- 超时默认 **5 分钟**，超时自动 deny，避免 Bot 永久挂起。

### 3.4 `core/approval_mcp.py`（新文件）— stdio MCP 审批桥

- 一个极简 MCP server（用已装的 `mcp` 库，或手写 JSON-RPC over stdio），暴露工具 `ask`。
- `ask(command, tool, reason)` 流程：
  1. 生成 `requestId`，写 approvals 表 `pending`
  2. 轮询 approvals 表等决定（每 0.5s），最多 5 分钟
  3. 拿到 allow → 返回 `{"behavior":"allow"}`；deny/超时 → 返回 `{"behavior":"deny","message":"..."}`
- 通过环境变量拿到 db 路径和 chatId（由 `--mcp-config` 的 env 注入）。
- stdio 通信，无窗口，符合 `console=False`。

> 实施第一步要验证：`--permission-prompt-tool` 的具体返回格式（allow/deny 字段名）以本机 CLI 实测为准，按实测调整 `ask` 的返回值。这是本方案唯一的技术赌点。

### 3.5 `app.py` — 挂审批路由

```
POST /ai/chat/approval      body: {requestId, decision: "allow"|"deny"}  → 写回 approvals 表
GET  /ai/chat/approval/pending?chatId=   → 列出待审批项（刷新页面恢复弹窗用）
```

路由薄壳，参数校验和落库交给 `core/approval.py`。

### 3.6 `web/index.html` + `web/app.js` + `web/style.css` — 前端

**(a) 现有 `tool` 事件渲染增强**（app.js 395–402 行）：

现在是纯文字 chip：`工具 · Bash`。改成可展开的过程行：

```
▸ Bash   Get-Process | Sort-Object CPU...        0.8s  ✓
```

- 收 `type:"tool"` 的 `status:running|ok|error`、`summary`、`ms`（后端已经在发这些字段）
- running 显示转圈/待定，ok/error 显示结果与耗时
- 点击展开完整 summary

**(b) 新增 `approval_request` 弹窗**：

- 收到事件 → 弹出确认卡片，显示：要执行什么命令、为什么要确认、允许/拒绝按钮
- 点按钮 → POST `/ai/chat/approval`
- 刷新页面时通过 `GET /ai/chat/approval/pending` 恢复未处理的弹窗
- 5 分钟超时后卡片自动消失并标注「已超时拒绝」

**(c) 契约/档位说明**：Bot 配置里不必再显示 read/act 两档（新模型是整机授权 + 安装确认）；改为一段说明文字，讲清"整机可用，安装/卸载会问你"。保留字段兼容旧数据即可。

### 3.7 `core/agent_bots.py` — 档位字段处理

- `LEVELS` / `DEFAULT_LEVEL` 保留以兼容旧配置，但界面不再强调两档（见 3.6c）。
- 旧 `read` / `act` 数据不删除、不迁移，只是不再决定行为；行为改由新契约统一控制。

### 3.8 `packaging/backend.spec` — 打包

**本方案不装 SDK，无需新增 hiddenimports**（`mcp` 库若被 approval_mcp.py 引用则需加；若手写 JSON-RPC 则零新增依赖）。这是相对 SDK 方案最大的优势。

---

## 4. 非 Claude CLI 的降级

doubao / codebuddy / codex / 其它 CLI：

- 保持现有子进程调用，**不接 MCP 审批桥**（它们没有等价的 `--permission-prompt-tool` 组合）。
- 安装/卸载约束靠 prompt 契约（3.1 里那段"唯一禁止"）软性生效。
- 没有任何系统级拦截，也没有弹窗——这点在文档和界面都要明说，避免误解。
- 用户若给非 Claude Bot 派了需要装软件的活，契约会让它停下来问人，人答完再继续（走现有对话），效果接近但强度弱于 Claude 的硬闸门。

---

## 5. 实施顺序（每步可独立验证）

1. **验证赌点**：写最小脚本，确认本机 `claude -p --permission-prompt-tool` 能被外部 MCP 工具接住并返回 allow/deny。通了继续，不通则回退到 SDK 方案（届时再评估打包代价）。
2. **建 approval 层**：`core/approval.py`（表 + 判定 + 等待）。
3. **写 MCP 桥**：`core/approval_mcp.py`，本地验证 `ask()` 能挂起/回填。
4. **改 Claude 参数**：`agent_chat.py` 的 `_adapter_args` + 生成 `--mcp-config`。
5. **改契约**：`bot_home.py` 的 `_AGENTS_TEMPLATE`，重建 Bot 家目录使契约生效。
6. **挂路由**：`app.py` 的两个审批端点。
7. **前端**：增强 tool 渲染 + 审批弹窗 + 刷新恢复。
8. **端到端**：实测「电脑卡了帮我处理」全流程；实测 `winget install` 类命令确实弹窗；实测拒绝后 Bot 正确收尾。
9. **打包**：跑一次 PyInstaller，确认 MCP 桥被正确收进 backend 且无窗口环境下能启动。
10. **文档 + 提交**：更新 README 接口表与能力说明，提交到 GitHub。

---

## 6. 风险与已知限制

| 风险 | 说明 / 对策 |
|---|---|
| `--permission-prompt-tool` 返回格式 | 唯一赌点；实施步骤 1 先验证，按实测调整 |
| manual 模式打扰 | 审批工具内先判定，只拦安装类；其余直接 allow |
| 审批挂起卡死 Bot | 5 分钟超时自动 deny；中断 Bot 时一并清理 pending 审批 |
| 非 Claude 无硬闸门 | 已明确降级为 prompt 软约束，界面/文档说明 |
| computer use 缺失 | 本轮不做；GUI 自动化是独立议题 |
| 整机授权的安全面 | 契约禁止翻无关隐私；但无系统级文件隔离，依赖 Bot 自觉 + 用户信任 |
| 打包带 MCP 桥 | 若用 `mcp` 库需加 hiddenimports；手写 JSON-RPC 则零新增依赖 |

---

## 7. 本轮明确不做

- computer use（截图 / 鼠标 / 键盘）
- 三档权限选择器（改为「整机授权 + 安装确认」单一模型）
- plan 模式 / AskUserQuestion 原生化
- SDK 接入
