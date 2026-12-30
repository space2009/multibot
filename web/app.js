/* 多 Bot 协作系统 · 前端
   两栏：左侧 Bot 列表（新建/配置/删除），右侧对话 + 任务板。
   数据只有三处：/ai/bots、/ai/agent-options、/ai/* 对话流。 */

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.prototype.slice.call(document.querySelectorAll(sel));

const state = {
  bots: [],
  groups: [],
  // 生产小组：一个组 = 预设铺出来的一排成员 Bot。成员仍是普通 Bot，只是归组显示。
  crews: [],
  editingCrewPreset: null,
  menuCrewId: null,
  clis: [],
  missing: [],
  hasNpm: true,
  installing: null,
  currentId: null,
  // 群聊选中时 currentId 为 null、currentGroupId 有值：两种会话互斥。
  currentGroupId: null,
  editingGroupId: null,
  running: false,
  // 当前会话的运行态只是后端 live 的镜像；真正的事实源是 /ai/chat/live + 日志。
  // 视图（气泡、状态条、历史数组）随时可以整块拆掉重建，运行态不受影响。
  busy: false,
  // 全前端只有这一条流：{ key, chatId, ctrl }。切走就掉读者，不动后端那一轮。
  live: null,
  // key -> { chatId, running, lastSeq }：每个会话的运行态，切走也留着。
  runs: {},
  syncing: false,
  // 是否黏底跟随：用户往上翻阅读就暂停，期间新消息不抢滚动位置，
  // 底部浮出圆形 ↓ 按钮，点回最新再恢复跟随。
  followLatest: true,
  // 整包重建历史期间置真：这时的滚动是逐条 DOM 插入的副产物，没有意义，
  // 攒到最后一次性落位（pinToBottom），否则会变成一路滑到底的动画。
  batching: false,
  editingId: null,
  menuBotId: null,
  history: [],
  // 后台 worker：侧栏父 bot 行下面的那几行。数据只有 /ai/workers/gui/board 一处。
  workers: [],
  workerMax: 0,
  // 上一拍还在跑的 worker id：用来认出「刚刚收工」的那一下
  workerLive: new Set(),
  // 收工时要在父行闪一下的 bot
  workerFlash: new Set(),
  // 哪个 bot 的「还有 N 个」被点开了：点开就画全
  workerAll: new Set(),
  // 面板在展开正文的 worker id（子行点名字才展开，默认不展开）
  workerOpen: null,
  workerText: {},
  // 后端认的「这一轮在跑」的 bot id：/ai/bots 的 running。切走也准。
  runningBots: new Set(),
  // 人这一侧的未读：键是 "bot:<id>" / "group:<id>"，值是 { count, preview, at, name }。
  // 只有一处来源（/ai/notify），notify.js 每 5 秒刷一次，这里只负责画。
  unread: {},
  // 按 cliId 缓存探测器结果：模型清单要 spawn 一次 CLI，不能每敲一下就探
  options: {},
  optionsAt: {},
};

/* ---------------- 弹簧曲线 ---------------- */

/* 阻尼弹簧多点采样成 linear()：真过冲、真回落，比 cubic-bezier 的"冲一下再停"像弹簧 */
function springCurve(k, c, dur, n) {
  const dt = dur / 1000 / n;
  const sub = 12;
  let x = 0;
  let v = 0;
  const out = [];
  for (let i = 0; i <= n; i++) {
    out.push(x);
    for (let s = 0; s < sub; s++) {
      // 目标为 1：ẍ = k(1-x) - cẋ，从静止起步才有真实过冲
      const a = k * (1 - x) - c * v;
      v += a * dt / sub;
      x += v * dt / sub;
    }
  }
  // 末点钉到 1：否则过渡结束瞬间会从 1.01x 弹回位，看得见一下「顿」
  out[out.length - 1] = 1;
  const seg = 100 / n;
  return (
    "linear(" +
    out.map((p, i) => `${+p.toFixed(4)} ${+(i * seg).toFixed(2)}%`).join(",") +
    ")"
  );
}
try {
  document.documentElement.style.setProperty("--e-spring", springCurve(190, 21, 460, 44));
} catch {
  /* 不支持 linear() 就保留 cubic-bezier 兜底 */
}

/* ---------------- 工具 ---------------- */

// 令牌头：登录门（auth.js）装上之后每个请求都得带；没装就空对象（老页面/单元测试）。
const authHeaders = () => (window.MBAuth ? window.MBAuth.headers() : {});

// 图片要走 <img src>，浏览器不会给它带 Authorization 头，所以地址上挂一张票
// （后端只对 GET 的 /ai/uploads/*、/ai/assets/*/thumb|raw 认 ?t=，写接口仍然只认头）。
const mediaUrl = (path) => {
  const tok = window.MBAuth && window.MBAuth.token ? window.MBAuth.token() : "";
  if (!tok || !path) return path;
  return path + (path.includes("?") ? "&" : "?") + "t=" + encodeURIComponent(tok);
};

// 附件行的取图地址：bot 给的是外链就直接用，其余一律是本机 uploads。
const attachmentSrc = (a) => {
  const raw = a.url || (a.id ? `/ai/uploads/${a.id}` : "");
  if (!raw) return "";
  return /^(https?:|data:|blob:)/i.test(raw) ? raw : mediaUrl(raw);
};

async function api(path, options = {}) {
  const opts = { ...options };
  // 头要合并而不是让 options 整体顶掉：以前 options.headers 一并就会丢 Content-Type
  opts.headers = { "Content-Type": "application/json", ...(options.headers || {}) };
  // 走登录门的 wrap：401 会自动换一次新会话再重试，换不到就摆登录页
  const res = await (window.MBAuth ? window.MBAuth.wrap(path, opts) : fetch(path, opts));
  const type = res.headers.get("content-type") || "";
  if (!type.includes("application/json")) {
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    return res;
  }
  const data = await res.json();
  if (!res.ok) {
    throw new Error(data.detail || data.reason || data.code || `HTTP ${res.status}`);
  }
  return data;
}

const post = (path, body) =>
  api(path, { method: "POST", body: JSON.stringify(body || {}) });

// 壳里的 WebView 不放行 <a target="_blank"> 的外部跳转（点了没反应），
// 所以所有外部链接统一转给后端，由系统默认浏览器打开。
document.addEventListener("click", async (e) => {
  const el = e.target instanceof Element ? e.target.closest("a[href]") : null;
  if (!el) return;
  const href = el.getAttribute("href") || "";
  if (href.startsWith("#")) return;
  if (!/^(https?:|mailto:)/i.test(href)) return;
  if (e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
  e.preventDefault();
  e.stopPropagation();
  try {
    const res = await api(`/ai/open?url=${encodeURIComponent(href)}`);
    if (res && res.ok) return;
  } catch (_) {
    /* 后端打不开就往下退 */
  }
  if (window.open(href, "_blank", "noopener")) return;
  try {
    await navigator.clipboard.writeText(href);
    toast("已复制链接，粘到浏览器打开");
  } catch (_) {
    toast("链接打不开，先手动复制");
  }
});

const initial = (name) => (String(name || "?").trim()[0] || "?").toUpperCase();

function escapeHtml(text) {
  return String(text ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

// 一个 Bot 一种颜色：按它在 Bot 列表里的位置取色板，10 个播完才循环。
const AV_COLORS = 10;

function botAvatarClass(bot) {
  const i = state.bots.findIndex((b) => b.id === bot?.id);
  return "av-" + ((Math.max(i, 0) % AV_COLORS) + 1);
}

// 距底部不超过这个距离算贴底跟随；翻上去超过它就暂停，不把人拽回去。
const SCROLL_FOLLOW_GAP = 48;

function messageBox() {
  return $("#messages");
}

function scrollBottom() {
  // 翻上去阅读期间，新消息 / 流式增量都不抢滚动位置。
  if (state.batching || !state.followLatest) return;
  const box = messageBox();
  box.scrollTop = box.scrollHeight;
}

function pinToBottom() {
  // 进会话的一次性落位：.messages 上是 scroll-behavior:smooth，直接赋 scrollTop
  // 会被渲染成一段从顶部滑下来的动画，中途的 scroll 事件还会把 followLatest 判成
  // false、永久停在半路。落位这一下必须瞬时，所以临时压掉平滑。
  const box = messageBox();
  const apply = () => {
    const prev = box.style.scrollBehavior;
    box.style.scrollBehavior = "auto";
    box.scrollTop = box.scrollHeight;
    if (prev) box.style.scrollBehavior = prev;
    else box.style.removeProperty("scroll-behavior");
  };
  apply();
  // 代码块高亮、工具行这些会在本帧之后才撑开高度，差出一行的距离。
  // 下一帧再校一次，仍然瞬时；这期间人要真往上翻了就不再拽回来。
  requestAnimationFrame(() => {
    if (state.followLatest) apply();
  });
  // 落位已经到底，跟随状态直接归位；别等异步 scroll 事件再算一遍。
  state.followLatest = true;
  updateJumpLatest();
}

function atBottom() {
  const box = messageBox();
  const gap = box.scrollHeight - box.scrollTop - box.clientHeight;
  return gap <= SCROLL_FOLLOW_GAP;
}

function updateJumpLatest() {
  const btn = $("#jumpLatest");
  if (!btn) return;
  const hasMsg = messageBox().querySelector(".msg") !== null;
  btn.hidden = !hasMsg || state.followLatest;
}

function jumpToLatest() {
  const box = messageBox();
  box.scrollTop = box.scrollHeight;
  state.followLatest = true;
  updateJumpLatest();
}

function onMessagesScroll() {
  state.followLatest = atBottom();
  updateJumpLatest();
}

const EMPTY_ICON = `<svg width="26" height="26" viewBox="0 0 26 26" fill="none">
  <circle cx="8" cy="9" r="3" stroke="currentColor" stroke-width="1.2"/>
  <circle cx="18" cy="9" r="3" stroke="currentColor" stroke-width="1.2"/>
  <circle cx="13" cy="18" r="3" stroke="currentColor" stroke-width="1.2"/>
  <path d="M10.4 11.2l1.8 4.2M15.6 11.2l-1.8 4.2" stroke="currentColor" stroke-width="1.1" stroke-linecap="round"/>
</svg>`;

function emptyBlock(text) {
  return `<div class="empty">${EMPTY_ICON}<span>${escapeHtml(text)}</span></div>`;
}

/* ---------------- toast ---------------- */

const toastEl = $("#toast");
let toastTimer = null;

function hideToast() {
  toastEl.classList.remove("show");
}

function toast(msg, action) {
  toastEl.textContent = "";
  const span = document.createElement("span");
  span.textContent = msg;
  toastEl.append(span);
  if (action) {
    const btn = document.createElement("button");
    btn.textContent = action.label;
    btn.addEventListener("click", () => {
      action.fn();
      hideToast();
    });
    toastEl.append(btn);
  }
  toastEl.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(hideToast, action ? 5200 : 2200);
}

/* ---------------- 浮层定位 ---------------- */

let openPop = null;
let popOpenAt = 0;

function showPop(pop, anchor, side) {
  if (openPop && openPop !== pop) openPop.classList.remove("show");
  pop.dataset.side = side || "below";
  pop.classList.add("show");
  popOpenAt = Date.now();

  const r = pop.getBoundingClientRect();
  const ar = anchor.getBoundingClientRect ? anchor.getBoundingClientRect() : anchor;
  const pad = 10;
  let left = ar.left;
  let top = pop.dataset.side === "above" ? ar.top - r.height - 7 : ar.bottom + 7;

  if (left + r.width > innerWidth - pad) left = ar.right - r.width;
  left = Math.max(pad, Math.min(left, innerWidth - r.width - pad));
  if (top < pad) top = ar.bottom + 7;
  if (top + r.height > innerHeight - pad) top = ar.top - r.height - 7;

  pop.style.left = left + "px";
  pop.style.top = top + "px";
  pop.style.setProperty("--ox", ar.left + ar.width / 2 - left + "px");
  openPop = pop;
}

function hidePop() {
  if (openPop) {
    openPop.classList.remove("show");
    openPop = null;
  }
  $$(".chip.open").forEach((el) => el.classList.remove("open"));
}

function pointAnchor(x, y) {
  return { left: x, right: x, top: y, bottom: y, width: 0, height: 0 };
}

document.addEventListener(
  "mousedown",
  (e) => {
    if (Date.now() - popOpenAt < 240) return;
    if (!openPop) return;
    if (openPop.contains(e.target)) return;
    if (e.target.closest(".chip") || e.target.closest(".bot-more")) return;
    hidePop();
  },
  true
);

document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape") return;
  hidePop();
  const view = $("#assetView");
  if (view && !view.hidden) {
    closeAssetView();
    return;
  }
  const dlg = document.querySelector("dialog[open]");
  if (dlg) closeDlg(dlg);
});

/* ---------------- 弹窗进出场 ---------------- */

function openDlg(dlg) {
  if (!dlg || dlg.open) return;
  dlg.classList.remove("closing");
  dlg.showModal();
}

function closeDlg(dlg) {
  if (!dlg || !dlg.open) return;
  dlg.classList.add("closing");
  setTimeout(() => {
    dlg.classList.remove("closing");
    if (dlg.open) dlg.close();
  }, 180);
}

$$("dialog.editor").forEach((dlg) => {
  dlg.addEventListener("cancel", (e) => {
    e.preventDefault();
    closeDlg(dlg);
  });
  // 点遮罩关闭：dialog 本体之外的点击落在 dialog 元素上。
  // 但按下和松开都必须在遮罩上才算数——否则在面板里按住拖动、松手落到遮罩，
  // 浏览器会把 click 派发到两者的共同祖先（也就是 dialog），弹窗就被顺手关掉了。
  let downOnBackdrop = false;
  dlg.addEventListener(
    "pointerdown",
    (e) => {
      downOnBackdrop = e.target === dlg;
    },
    true,
  );
  dlg.addEventListener("click", (e) => {
    const fromBackdrop = downOnBackdrop;
    downOnBackdrop = false;
    if (e.target === dlg && fromBackdrop) closeDlg(dlg);
  });
  dlg.querySelectorAll("[data-close]").forEach((btn) => {
    btn.addEventListener("click", () => closeDlg(dlg));
  });
});

/* ---------------- 通用确认 ---------------- */

const confirmDialog = $("#confirmDialog");
let confirmHandler = null;

function askConfirm({ title, text, box, okLabel, danger = true }, onOk) {
  $("#confirmTitle").textContent = title || "确认";
  $("#confirmText").innerHTML = text || "";
  const boxEl = $("#confirmBox");
  if (box) {
    boxEl.textContent = box;
    boxEl.hidden = false;
  } else {
    boxEl.hidden = true;
    boxEl.textContent = "";
  }
  const ok = $("#confirmOk");
  ok.textContent = okLabel || "确定";
  ok.className = "btn " + (danger ? "danger" : "primary");
  confirmHandler = onOk || null;
  openDlg(confirmDialog);
  setTimeout(() => ok.focus(), 90);
}

$("#confirmCancel").addEventListener("click", () => closeDlg(confirmDialog));
$("#confirmOk").addEventListener("click", async () => {
  const fn = confirmHandler;
  confirmHandler = null;
  closeDlg(confirmDialog);
  if (fn) await fn();
});

/* ---------------- 主题 ----------------
   三态：light / dark / auto（跟随系统）。入口在账户面板的「外观」，这里只管应用与跟随。 */

const THEME_KEY = "multibot-theme";
const themeMedia = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;

function resolveTheme(mode) {
  if (mode === "auto") return themeMedia && themeMedia.matches ? "dark" : "light";
  return mode === "dark" ? "dark" : "light";
}

function applyTheme(mode) {
  const next = mode === "dark" || mode === "light" || mode === "auto" ? mode : "light";
  document.documentElement.dataset.theme = resolveTheme(next);
  localStorage.setItem(THEME_KEY, next);
  return next;
}

window.MBTheme = {
  apply: applyTheme,
  current: () => localStorage.getItem(THEME_KEY) || "light",
};

applyTheme(localStorage.getItem(THEME_KEY) || "light");
if (themeMedia && themeMedia.addEventListener) {
  themeMedia.addEventListener("change", () => {
    if ((localStorage.getItem(THEME_KEY) || "light") === "auto") applyTheme("auto");
  });
}

/* ---------------- Bot 列表 ---------------- */

async function loadClis(force = false) {
  const el = $("#cliSummary");
  const pip = $("#cliPip");
  try {
    const data = await api(force ? "/ai/cli/scan" : "/ai/cli", {
      method: force ? "POST" : "GET",
    });
    state.clis = data.clis || [];
    state.missing = data.missing || [];
    state.hasNpm = !!data.hasNpm;
    const ok = state.clis.filter((c) => c.ok);
    const missing = state.missing;
    el.textContent = ok.length
      ? `CLI ${ok.length} 就绪` + (missing.length ? ` · ${missing.length} 可装` : "")
      : missing.length
        ? `无可用 CLI · ${missing.length} 可装`
        : "没有探测到可用的 CLI";
    el.title = [
      ...state.clis.map((c) => `${c.id} ${c.ok ? c.version : "不可用：" + (c.reason || "")}`),
      ...missing.map((m) => `${m.id} 未安装（可一键装）`),
    ].join("\n");
    pip.className = ok.length ? "pip" : "pip warn";
    if ($("#cliPanel").open) renderCliPanel();
  } catch (err) {
    el.textContent = `CLI 探测失败：${err.message}`;
    pip.className = "pip warn";
  }
}

async function loadBots() {
  const data = await api("/ai/bots");
  state.bots = data.bots || [];
  // /ai/bots 本来就回了 running，以前只取 bots、运行态全靠本地猜，切走就丢。
  state.runningBots = new Set(data.running || []);
  renderBots();
  renderCrews();

  if (!state.bots.length) {
    state.currentId = null;
    renderHead();
    $("#messages").innerHTML = emptyBlock("还没有 Bot，点左上角 + 新建一个。");
    return;
  }
  const stillThere = state.bots.some((b) => b.id === state.currentId);
  // 正在看群聊时不要被"重载 Bot 列表"踢回某个 Bot。
  if (stillThere || currentGroup()) return;
  // 重开窗口/刷新回来，先回到上次那个会话，别把人扔到列表第一个。
  const last = preferredKey();
  const wanted = last.startsWith("bot:") ? state.bots.find((b) => `bot:${b.id}` === last) : null;
  await selectBot((wanted || state.bots[0]).id);
}

/* ---------------- worker：父 bot 行下面挂子行 ---------------- */

const WORKER_LIVE = new Set(["starting", "running"]);
const WORKER_ROWS_MAX = 8;

async function loadWorkers() {
  let data;
  try {
    data = await api("/ai/workers/gui/board");
  } catch {
    return; // 后端刚起 / 这一拍撞上了：不把界面搞成错误页，下一拍再来
  }
  const rows = data.workers || [];
  const liveNow = new Set(rows.filter((r) => WORKER_LIVE.has(r.state)).map((r) => r.id));
  // 刚收工的那一下：父行折叠着就别让它悄悄消失，闪个点。
  for (const id of state.workerLive) {
    if (liveNow.has(id)) continue;
    const gone = state.workers.find((w) => w.id === id);
    if (gone && workersFolded(gone.parent_bot_id)) flashWorker(gone.parent_bot_id);
  }
  state.workerLive = liveNow;
  state.workers = rows;
  state.workerMax = data.max || 0;
  renderBots();
  renderCrews();
}

function flashWorker(botId) {
  state.workerFlash.add(botId);
  setTimeout(() => {
    state.workerFlash.delete(botId);
    renderBots();
  }, 2000);
}

function botWorkers(botId) {
  return state.workers.filter((w) => w.parent_bot_id === botId);
}

function workersFolded(botId) {
  try {
    return localStorage.getItem(`workers:${botId}:folded`) === "1";
  } catch {
    return false;
  }
}

function setWorkersFolded(botId, folded) {
  try {
    localStorage.setItem(`workers:${botId}:folded`, folded ? "1" : "0");
  } catch {
    /* 存不下就这一屏有效，不影响看 */
  }
}

function workerAge(row) {
  const now = Date.now() / 1000;
  const from = Number(row.started_at || row.created_at || now);
  const to = WORKER_LIVE.has(row.state) ? now : Number(row.ended_at || now);
  const sec = Math.max(0, Math.round(to - from));
  if (sec < 60) return `${sec}s`;
  if (sec < 3600) return `${Math.floor(sec / 60)}m${String(sec % 60).padStart(2, "0")}s`;
  return `${Math.floor(sec / 3600)}h${String(Math.floor((sec % 3600) / 60)).padStart(2, "0")}m`;
}

function workerStateText(state) {
  return (
    { starting: "启动中", running: "在跑", done: "完成", failed: "失败", stopped: "被停", orphaned: "失去执行者" }[
      state
    ] || state || ""
  );
}

function workerRow(row, last) {
  const li = document.createElement("li");
  li.className =
    "wrow" +
    (last ? " last" : "") +
    (WORKER_LIVE.has(row.state) ? " wlive" : " wdone");
  li.dataset.worker = row.id;
  li.title = `${row.id}${row.reason ? " · " + row.reason : ""}`;

  const dot = document.createElement("span");
  dot.className = "wdot " + (row.state || "");

  const name = document.createElement("button");
  name.className = "wname";
  // worktree 里的 label 可能是任务首行，别让它把行撑开
  name.textContent = String(row.label || row.id.replace(/^worker-/, "")).slice(0, 40);
  name.title = `${workerStateText(row.state)}${row.reason ? "：" + row.reason : ""}（点开看这一截输出）`;

  const meta = document.createElement("span");
  meta.className = "wmeta";
  meta.textContent = WORKER_LIVE.has(row.state) ? `已跑 ${workerAge(row)}` : workerAge(row);

  const stop = document.createElement("button");
  stop.className = "wstop";
  stop.title = "停掉这个 worker";
  stop.innerHTML =
    '<svg width="9" height="9" viewBox="0 0 9 9"><rect x="1" y="1" width="7" height="7" rx="1.4" fill="currentColor"/></svg>';

  name.addEventListener("click", (e) => {
    e.stopPropagation();
    toggleWorkerOutput(row);
  });
  stop.addEventListener("click", async (e) => {
    e.stopPropagation();
    stop.remove();
    await haltWorker(row);
  });
  li.addEventListener("click", () => selectBot(row.parent_bot_id));

  li.append(dot, name, meta);
  if (WORKER_LIVE.has(row.state)) li.append(stop);
  return li;
}

async function haltWorker(row) {
  try {
    await post(`/ai/workers/gui/${encodeURIComponent(row.id)}/halt`, {});
    $("#hint").textContent = `已停掉 ${row.label || row.id}`;
  } catch (err) {
    $("#hint").textContent = `停下失败：${err.message}`;
  }
  loadWorkers();
}

async function toggleWorkerOutput(row) {
  if (state.workerOpen === row.id) {
    state.workerOpen = null;
    renderBots();
    return;
  }
  state.workerOpen = row.id;
  renderBots();
  if (!state.workerText[row.id]) {
    try {
      const data = await api(`/ai/workers/gui/${encodeURIComponent(row.id)}/tail?chars=1200`);
      state.workerText[row.id] = String(data.text || "").trim() || "（还没有输出）";
    } catch (err) {
      state.workerText[row.id] = `取不到输出：${err.message}`;
    }
  }
  if (state.workerOpen === row.id) renderBots();
}

/* 未读红点：数据只有 /ai/notify 一处（notify.js 每 5 秒一刷）。没有就返回 null，
   行结构跟以前完全一样 —— 不为一个空 span 改动布局。 */
function unreadBadge(kind, id) {
  const row = state.unread[`${kind}:${id}`];
  const n = Number(row && row.count) || 0;
  if (!n) return null;
  const badge = document.createElement("span");
  badge.className = "unread";
  badge.textContent = n > 99 ? "99+" : String(n);
  badge.title = String((row && row.preview) || "");
  return badge;
}

function renderBots() {
  const list = $("#botList");
  list.innerHTML = "";
  // 已归组的成员在小组下面显示，Bots 里不再来一遍（否则同一个 bot 两处出现）
  const inCrew = crewMemberIds();
  const loose = state.bots.filter((bot) => !inCrew.has(bot.id));

  for (const bot of loose) {
    const li = document.createElement("li");
    li.className = "bot" + (bot.id === state.currentId ? " active" : "") + (bot.enabled ? "" : " off");
    li.dataset.id = bot.id;
    li.title = bot.name;

    const av = document.createElement("span");
    av.className = "av " + botAvatarClass(bot);
    av.textContent = initial(bot.name);

    const txt = document.createElement("span");
    txt.className = "bot-txt";
    const name = document.createElement("span");
    name.className = "bot-n";
    name.textContent = bot.name;
    const meta = document.createElement("span");
    meta.className = "bot-s";
    const parts = [bot.cliId || "未绑 CLI", bot.level === "act" ? "执行" : "只读"];
    if (!bot.enabled) parts.push("停用");
    if (botRunning(bot.id)) parts.push("运行中");
    meta.textContent = parts.join(" · ");
    txt.append(name, meta);

    const more = document.createElement("button");
    more.className = "bot-more";
    more.title = "配置";
    more.innerHTML = `<svg width="14" height="14" viewBox="0 0 14 14" fill="currentColor"><circle cx="2.6" cy="7" r="1.15"/><circle cx="7" cy="7" r="1.15"/><circle cx="11.4" cy="7" r="1.15"/></svg>`;

    const workers = botWorkers(bot.id);
    const folded = workersFolded(bot.id);

    li.append(av, txt);
    const badge = unreadBadge("bot", bot.id);
    if (badge) li.append(badge);
    if (workers.length) {
      // 有子行才给折叠箭头：没有 worker 的 bot 行跟原来一模一样。
      const fold = document.createElement("button");
      fold.className = "bot-fold" + (folded ? " folded" : "");
      fold.title = folded ? `展开 ${workers.length} 个 worker` : "收起 worker";
      fold.innerHTML = `<svg width="9" height="9" viewBox="0 0 9 9" fill="none"><path d="M1.6 2.9L4.5 6l2.9-3.1" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
      fold.addEventListener("click", (e) => {
        e.stopPropagation();
        setWorkersFolded(bot.id, !folded);
        renderBots();
      });
      li.append(fold);
    }
    li.append(more);
    if (state.workerFlash.has(bot.id)) {
      const spark = document.createElement("span");
      spark.className = "bot-spark";
      li.append(spark);
    }

    li.addEventListener("click", (e) => {
      if (e.target.closest(".bot-more")) return;
      selectBot(bot.id);
    });

    li.addEventListener("contextmenu", (e) => {
      e.preventDefault();
      state.menuBotId = bot.id;
      selectBot(bot.id);
      showPop($("#botMenu"), pointAnchor(e.clientX, e.clientY));
    });

    more.addEventListener("click", (e) => {
      e.stopPropagation();
      e.preventDefault();
      state.menuBotId = bot.id;
      const same = openPop === $("#botMenu") && Date.now() - popOpenAt > 240;
      if (same) {
        hidePop();
        return;
      }
      showPop($("#botMenu"), more);
    });

    list.append(li);

    // 子行紧跟在父行后面：同一棵树、同一个滚动区，不另起一块面板。
    if (workers.length && !folded) {
      const cap = state.workerAll.has(bot.id) ? workers.length : WORKER_ROWS_MAX;
      const shown = workers.slice(0, cap);
      shown.forEach((row, i) => {
        list.append(workerRow(row, i === shown.length - 1 && workers.length <= cap));
        if (state.workerOpen === row.id) list.append(workerOutRow(row));
      });
      if (workers.length > cap) {
        const rest = document.createElement("li");
        rest.className = "wmore last";
        rest.textContent = `还有 ${workers.length - cap} 个在跑`;
        rest.title = "点开画全（同一父 bot 最多能挂到名额池上限）";
        rest.addEventListener("click", (e) => {
          e.stopPropagation();
          state.workerAll.add(bot.id);
          renderBots();
        });
        list.append(rest);
      }
    }
  }
  renderGroups();
}

function workerOutRow(row) {
  const li = document.createElement("li");
  li.className = "wout";
  const pre = document.createElement("pre");
  pre.textContent = state.workerText[row.id] || "取输出中…";
  li.append(pre);
  li.addEventListener("click", (e) => e.stopPropagation());
  return li;
}

/* ---------------- 群聊 ---------------- */

function currentGroup() {
  return state.groups.find((g) => g.id === state.currentGroupId) || null;
}

function botByName(name) {
  return state.bots.find((b) => b.name === name) || null;
}

function memberNames(group) {
  const names = (group?.members || [])
    .map((id) => (state.bots.find((b) => b.id === id) || {}).name)
    .filter(Boolean);
  return names.join("、");
}

function renderGroups() {
  const list = $("#groupList");
  if (!list) return;
  list.innerHTML = "";

  for (const group of state.groups) {
    const li = document.createElement("li");
    li.className = "bot" + (group.id === state.currentGroupId ? " active" : "");
    li.dataset.id = group.id;
    li.title = group.name;

    const av = document.createElement("span");
    av.className = "av grp-av";
    av.innerHTML =
      '<svg width="14" height="14" viewBox="0 0 14 14" fill="none">' +
      '<circle cx="4.6" cy="5.2" r="1.9" stroke="currentColor" stroke-width="1.3"/>' +
      '<circle cx="9.4" cy="5.2" r="1.9" stroke="currentColor" stroke-width="1.3"/>' +
      '<path d="M2.2 11.4c.5-1.7 1.9-2.6 4-2.6M11.8 11.4c-.5-1.7-1.9-2.6-4-2.6" stroke="currentColor" stroke-width="1.3" stroke-linecap="round"/></svg>';

    const txt = document.createElement("span");
    txt.className = "bot-txt";
    const name = document.createElement("span");
    name.className = "bot-n";
    name.textContent = group.name;
    const meta = document.createElement("span");
    meta.className = "bot-s";
    const parts = [memberNames(group) || "没有成员"];
    if (group.id === state.currentGroupId && state.running) parts.push("运行中");
    meta.textContent = parts.join(" · ");
    txt.append(name, meta);

    const more = document.createElement("button");
    more.className = "bot-more";
    more.title = "群设置";
    more.innerHTML =
      '<svg width="14" height="14" viewBox="0 0 14 14" fill="currentColor">' +
      '<circle cx="2.6" cy="7" r="1.15"/><circle cx="7" cy="7" r="1.15"/><circle cx="11.4" cy="7" r="1.15"/></svg>';

    li.append(av, txt);
    const badge = unreadBadge("group", group.id);
    if (badge) li.append(badge);
    li.append(more);

    li.addEventListener("click", (e) => {
      if (e.target.closest(".bot-more")) return;
      selectGroup(group.id);
    });
    li.addEventListener("contextmenu", (e) => {
      e.preventDefault();
      state.menuBotId = null;
      state.menuGroupId = group.id;
      selectGroup(group.id);
      showPop($("#groupMenu"), pointAnchor(e.clientX, e.clientY));
    });
    more.addEventListener("click", (e) => {
      e.stopPropagation();
      e.preventDefault();
      state.menuGroupId = group.id;
      const same = openPop === $("#groupMenu") && Date.now() - popOpenAt > 240;
      if (same) {
        hidePop();
        return;
      }
      showPop($("#groupMenu"), more);
    });

    list.append(li);
  }
  syncFoldDots();
}

async function loadGroups() {
  try {
    const data = await api("/ai/groups");
    state.groups = data.groups || [];
  } catch {
    state.groups = [];
  }
  renderGroups();
}

async function selectGroup(groupId) {
  state.currentGroupId = groupId;
  state.currentId = null;
  if (typeof notifyRead === "function") notifyRead("group", groupId);
  await enterConversation();
}

/* 进一个会话：先把视图整块拆掉重建，再问后端这一轮还在不在跑。
   顺序是死的 —— 历史先落地（它独占消息区），确认还在跑才接流。 */
async function enterConversation() {
  const key = convKey();
  rememberLast(key);
  closeAssets(); // 从资产库点回一个会话：资产面板先退出，再按会话重建
  closeLive(); // 只掉读者；后端那一轮照跑，回来接着接
  hideStatus();
  liveBubble = null;
  state.history = [];
  setRunning(false);
  renderBots();
  renderHead();
  $("#messages").innerHTML = "";
  // 换会话重新贴底跟随，先藏回最新按钮。
  state.followLatest = true;
  updateJumpLatest();
  restoreDraft(key);
  if (state.currentGroupId) {
    await loadGroupMessages();
    await resumeGroupIfRunning();
    return;
  }
  // 模型/档位探测要 spawn 一次 CLI，和对话状态无关：并行去跑，不挡历史。
  loadOptions();
  await loadHistory();
  await syncRunning();
}

async function loadGroupMessages() {
  const group = currentGroup();
  if (!group) return;
  const gid = group.id;
  liveBubble = null;
  try {
    const data = await api(`/ai/groups/messages?groupId=${encodeURIComponent(gid)}`);
    if (state.currentGroupId !== gid) return;
    const rows = data.messages || [];
    state.history = rows.map((row) => ({
      role: row.role,
      text: row.text,
      author: row.author,
    }));
    if (!rows.length) {
      $("#messages").innerHTML = emptyBlock(`「${group.name}」还没开过口，先抛个话题。`);
      updateJumpLatest();
      return;
    }
    $("#messages").innerHTML = "";
    state.batching = true;
    try {
      for (const row of rows) {
        if (row.role === "user") {
          addMessage("user", row.text || "");
          continue;
        }
        const who =
          botByName(row.author) ||
          (row.author ? { id: row.botId || "", name: row.author } : null);
        addMessage("assistant", row.text || "", null, who);
      }
    } finally {
      state.batching = false;
    }
    pinToBottom();
  } catch (err) {
    if (state.currentGroupId !== gid) return;
    $("#messages").innerHTML = `<div class="err">读取群记录失败：${err.message}</div>`;
  }
}

async function selectBot(botId) {
  state.currentId = botId;
  state.currentGroupId = null;
  if (typeof notifyRead === "function") notifyRead("bot", botId);
  await enterConversation();
}

function currentBot() {
  return state.bots.find((b) => b.id === state.currentId) || null;
}

function menuBot() {
  return state.bots.find((b) => b.id === state.menuBotId) || null;
}

function renderHead() {
  // 资产库开着的时候标题栏归资产库：任何一次 renderHead 都不许把它覆盖回会话名
  if (assetPaneOpen()) {
    paintAssetTitle();
    return;
  }
  const group = currentGroup();
  const bot = currentBot();
  const input = $("#input");
  // 群聊里没有"某一个 Bot 的模型/档位"，这一排 chip 收起来。
  const hideChips = Boolean(group);
  for (const id of ["#modelBtn", "#effortBtn", "#levelBtn"]) $(id).hidden = hideChips;

  if (group) {
    $("#whoName").textContent = group.name;
    $("#whoRole").textContent = "群聊 · " + (memberNames(group) || "没有成员");
    input.placeholder = `给「${group.name}」说点什么，@ 指定谁来答…`;
    syncChips();
    return;
  }
  if (!bot) {
    $("#whoName").textContent = "未选择 Bot";
    $("#whoRole").textContent = "";
    input.placeholder = "先建一个 Bot";
    syncChips();
    return;
  }
  $("#whoName").textContent = bot.name;
  $("#whoRole").textContent = (bot.task || "").replace(/\s+/g, " ").slice(0, 160);
  input.placeholder = `给 ${bot.name} 说点什么…`;
  $("#selLevel").value = bot.level || "act";
  syncChips();
}

/* ---------------- Bot 操作菜单 ---------------- */

$("#botMenu").addEventListener("click", (e) => {
  const item = e.target.closest(".pop-item");
  if (!item) return;
  hidePop();
  const bot = menuBot();
  if (!bot) return;

  if (item.dataset.act === "edit") {
    openEditor(bot, false);
  } else if (item.dataset.act === "rename") {
    openEditor(bot, true);
  } else if (item.dataset.act === "del") {
    askConfirm(
      {
        title: "删除 Bot",
        text: `确定删除「<b>${escapeHtml(bot.name)}</b>」吗？`,
        box: "它的家目录和对话记录会一起删掉，不能恢复。",
        okLabel: "删除",
      },
      async () => {
        try {
          const data = await post("/ai/bots/delete", { botId: bot.id });
          if (!data.ok) throw new Error(data.reason || "删除失败");
          if (state.currentId === bot.id) state.currentId = null;
          await loadBots();
          // 配置删了但家目录被占用删不掉：如实说一声，别让人以为清干净了。
          toast(data.homeError ? `「${bot.name}」已删，家目录没删掉：${data.homeError}` : `已删除「${bot.name}」`);
        } catch (err) {
          toast(`删除失败：${err.message}`);
        }
      }
    );
  }
});

/* ---------------- 群聊菜单 / 新建群聊 ---------------- */

$("#btnNewGroup").addEventListener("click", () => openGroupEditor(null));
$("#btnGroupCancel").addEventListener("click", () => closeDlg($("#groupEditor")));

$("#groupMenu").addEventListener("click", (e) => {
  const item = e.target.closest(".pop-item");
  if (!item) return;
  hidePop();
  const group = state.groups.find((g) => g.id === state.menuGroupId) || null;
  if (!group) return;

  if (item.dataset.act === "edit") {
    openGroupEditor(group);
  } else if (item.dataset.act === "del") {
    askConfirm(
      {
        title: "删除群聊",
        text: `确定删除「<b>${escapeHtml(group.name)}</b>」吗？`,
        box: "这个群的对话记录和成员配置会一起删掉，Bot 本身不受影响。",
        okLabel: "删除",
      },
      async () => {
        try {
          const data = await post("/ai/groups/delete", { groupId: group.id });
          if (!data.ok) throw new Error(data.reason || "删除失败");
          if (state.currentGroupId === group.id) state.currentGroupId = null;
          await loadGroups();
          if (!state.currentGroupId) {
            if (state.bots.length) await selectBot(state.bots[0].id);
            else {
              renderHead();
              $("#messages").innerHTML = emptyBlock("还没有 Bot，点左上角 + 新建一个。");
            }
          }
          toast(`已删除群聊「${group.name}」`);
        } catch (err) {
          toast(`删除失败：${err.message}`);
        }
      }
    );
  }
});

function openGroupEditor(group) {
  state.editingGroupId = group ? group.id : null;
  $("#groupTitle").textContent = group ? "编辑群聊" : "新建群聊";
  $("#groupNote").textContent = "";
  $("#groupForm").elements.name.value = group ? group.name : "";

  const box = $("#groupMembers");
  box.innerHTML = "";
  // 只有"能干活"的 Bot 能进群：启用 + 绑了 CLI。
  const usable = state.bots.filter((b) => b.cliId && b.enabled !== false);
  const chosen = new Set(group ? group.members || [] : usable.slice(0, 2).map((b) => b.id));
  if (!usable.length) {
    box.innerHTML = '<div class="member-s">还没有能进群的 Bot：先去建一个并绑上 CLI。</div>';
  }
  for (const bot of usable) {
    const row = document.createElement("label");
    row.className = "member";
    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.value = bot.id;
    cb.checked = chosen.has(bot.id);
    const av = document.createElement("span");
    av.className = "av " + botAvatarClass(bot);
    av.textContent = initial(bot.name);
    const n = document.createElement("span");
    n.className = "member-n";
    n.textContent = bot.name;
    const s = document.createElement("span");
    s.className = "member-s";
    s.textContent = bot.cliId;
    row.append(cb, av, n, s);
    box.append(row);
  }
  openDlg($("#groupEditor"));
}

$("#groupForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const name = ($("#groupForm").elements.name.value || "").trim();
  const members = $$("#groupMembers input:checked").map((el) => el.value);
  if (!name) {
    $("#groupNote").textContent = "群名必填";
    return;
  }
  if (!members.length) {
    $("#groupNote").textContent = "至少勾一个 Bot";
    return;
  }
  const editing = state.editingGroupId;
  try {
    const data = editing
      ? await post("/ai/groups/update", { groupId: editing, name, members })
      : await post("/ai/groups/create", { name, members });
    closeDlg($("#groupEditor"));
    await loadGroups();
    if (editing) {
      renderHead();
      toast("群聊已更新");
    } else {
      await selectGroup(data.group.id);
      toast(`群聊「${name}」建好了`);
    }
  } catch (err) {
    $("#groupNote").textContent = err.message;
  }
});

/* ---------------- 模型 / 强度 / 档位 ---------------- */

/* 探测结果按 CLI 缓存 60 秒：模型清单要 spawn 一次 CLI，来回切 Bot 不该反复探。
   换 CLI 或点「刷新」时 force=true 重探。 */
async function fetchOptions(cliId, { force = false } = {}) {
  const key = String(cliId || "");
  const fresh = Date.now() - (state.optionsAt[key] || 0) < 60000;
  if (!force && key && state.options[key] && fresh) return state.options[key];
  const q = key ? `cliId=${encodeURIComponent(key)}` : "";
  const data = await api(`/ai/agent-options?${q}`);
  state.options[key] = data;
  state.optionsAt[key] = Date.now();
  return data;
}

/* 一个模型下拉项：值一定是能原样传给 --model 的 id，显示用探测器给的名字。 */
function modelOptionText(item) {
  const label = String(item.label || item.name || item.id || "");
  const note = String(item.note || "");
  if (!note || note === item.id || label.includes(note)) return label;
  return `${label} · ${note}`;
}

function fillModelSelect(select, data, current) {
  const detected = String(data.detectedLabel || "");
  select.innerHTML = "";
  const head = document.createElement("option");
  head.value = "";
  head.textContent = detected ? `跟随 CLI 默认（${detected}）` : "跟随 CLI 默认";
  select.append(head);
  for (const item of data.modelOptions || []) {
    const opt = document.createElement("option");
    opt.value = item.id;
    opt.textContent = modelOptionText(item);
    opt.title = item.id === (item.note || "") ? "" : item.id;
    select.append(opt);
  }
  const custom = document.createElement("option");
  custom.value = "__custom__";
  custom.textContent = "自定义…";
  select.append(custom);
  if (current && !(data.modelOptions || []).some((m) => m.id === current)) {
    const keep = document.createElement("option");
    keep.value = current;
    keep.textContent = `${current}（已保存，未在清单里）`;
    select.append(keep);
  }
  select.value = current || "";
}

/* 档位跟模型走：haiku 没有强度、opencode 把强度放在 model#variant 里。 */
function effortsForModel(data, modelId) {
  const list = (data.modelOptions || []).find((m) => m.id === modelId);
  if (list && Array.isArray(list.efforts) && list.efforts.length) return list.efforts;
  if (list && Array.isArray(list.efforts)) return [];
  return data.efforts || [];
}

function fillEfforts(select, efforts) {
  select.innerHTML = `<option value="">默认</option>`;
  for (const e of efforts || []) {
    const opt = document.createElement("option");
    opt.value = e;
    opt.textContent = e;
    select.append(opt);
  }
}

async function loadOptions() {
  const bot = currentBot();
  const selModel = $("#selModel");
  const selEffort = $("#selEffort");
  selModel.innerHTML = `<option value="">跟随 CLI 默认</option>`;
  selEffort.innerHTML = `<option value="">默认</option>`;
  $("#customModel").value = "";
  $("#customModelWrap").hidden = true;
  if (!bot) {
    syncChips();
    return;
  }
  const botId = bot.id;

  try {
    const data = await fetchOptions(bot.cliId || "");
    if (state.currentId !== botId) return; // 等待期间已切走，旧选项不回填
    state.options.bot = data;
    fillModelSelect(selModel, data, bot.defaultModel || "");
    fillEfforts(selEffort, effortsForModel(data, bot.defaultModel || ""));
    selEffort.value = bot.defaultEffort || "";
    $("#customModelWrap").hidden = selModel.value !== "__custom__";
    if (!data.cli) {
      $("#hint").textContent = "这个 Bot 还没绑 CLI，去配置里选一个。";
    } else if (!(data.modelOptions || []).length) {
      $("#hint").textContent = `${data.cli} 的模型清单没探到，可以手填一个模型名。`;
    } else {
      $("#hint").textContent = "";
    }
    renderModelPop(data);
    syncChips();
  } catch (err) {
    if (state.currentId !== botId) return;
    $("#hint").textContent = `选项读取失败：${err.message}`;
    syncChips();
  }
}

/* 当前真正要用的模型：选「自定义…」时取输入框里的名字 */
function pickedModel() {
  const value = $("#selModel").value;
  if (value === "__custom__") return $("#customModel").value.trim() || null;
  return value || null;
}

/* chip 只做外观：文案与可用性全部跟着原生控件的值走 */
function syncChips() {
  const model = pickedModel();
  $("#chipModel").textContent = model || "默认模型";
  $("#modelBtn").title = model ? `这一轮用 ${model}` : "这一轮用 CLI 默认模型";

  const effortSelect = $("#selEffort");
  const effort = effortSelect.value;
  const hasEfforts = effortSelect.options.length > 1;
  $("#chipEffort").textContent = effort || (hasEfforts ? "默认强度" : "无强度档");
  $("#effortBtn").disabled = !hasEfforts;
  $("#effortBtn").title = hasEfforts ? "这一轮的推理强度" : "这个模型没有强度档";

  const level = $("#selLevel").value;
  $("#chipLevel").textContent = level === "read" ? "只读" : "执行";
  $("#levelBtn").title = level === "read" ? "只能看，不能改" : "可读写本机，能跑命令";
}

function renderModelPop(data) {
  const box = $("#modelOpts");
  box.innerHTML = "";
  const current = $("#selModel").value;
  const detected = String(data.detectedLabel || "");

  const add = (value, name, desc, on) => {
    const row = document.createElement("div");
    row.className = "opt" + (on ? " on" : "");
    row.dataset.v = value;
    const txt = document.createElement("div");
    txt.className = "opt-txt";
    const n = document.createElement("div");
    n.className = "opt-n";
    n.textContent = name;
    txt.append(n);
    if (desc) {
      const d = document.createElement("div");
      d.className = "opt-d";
      d.textContent = desc;
      txt.append(d);
    }
    const radio = document.createElement("span");
    radio.className = "radio";
    row.append(txt, radio);
    box.append(row);
  };

  add("", "跟随 CLI 默认", detected || "不指定，让 CLI 自己挑", current === "");

  for (const item of data.modelOptions || []) {
    add(
      item.id,
      String(item.label || item.name || item.id),
      item.note && item.note !== item.id ? String(item.note) : item.id,
      current === item.id
    );
  }

  $("#modelInput").value = $("#customModel").value || "";
}

$("#modelOpts").addEventListener("click", (e) => {
  const row = e.target.closest(".opt");
  if (!row) return;
  const select = $("#selModel");
  select.value = row.dataset.v;
  select.dispatchEvent(new Event("change"));
  hidePop();
  syncChips();
  toast(row.dataset.v ? `模型改为 ${row.dataset.v}` : "模型跟随 CLI 默认");
});

$("#modelInput").addEventListener("keydown", (e) => {
  if (e.key !== "Enter") return;
  e.preventDefault();
  const name = e.target.value.trim();
  if (!name) return;
  $("#customModel").value = name;
  const select = $("#selModel");
  select.value = "__custom__";
  select.dispatchEvent(new Event("change"));
  hidePop();
  syncChips();
  toast(`模型改为 ${name}`);
});

$("#selModel").addEventListener("change", (e) => {
  const custom = e.target.value === "__custom__";
  $("#customModelWrap").hidden = !custom;
  // 换了模型，档位跟着换：haiku 这类模型压根没有强度档，得清空而不是留在上一档
  const data = state.options.bot || {};
  fillEfforts($("#selEffort"), effortsForModel(data, e.target.value || ""));
  syncChips();
});

/* 强度浮层：直接照搬原生 select 的选项，保证两边永远一致 */
function renderEffortPop() {
  const box = $("#effortOpts");
  const select = $("#selEffort");
  box.innerHTML = "";
  for (const opt of Array.from(select.options)) {
    const row = document.createElement("div");
    row.className = "opt" + (opt.value === select.value ? " on" : "");
    row.dataset.v = opt.value;
    const txt = document.createElement("div");
    txt.className = "opt-txt";
    const n = document.createElement("div");
    n.className = "opt-n";
    n.textContent = opt.textContent || "默认";
    txt.append(n);
    if (opt.value) {
      const d = document.createElement("div");
      d.className = "opt-d";
      d.textContent = opt.value;
      txt.append(d);
    }
    const radio = document.createElement("span");
    radio.className = "radio";
    row.append(txt, radio);
    box.append(row);
  }
}

$("#effortOpts").addEventListener("click", (e) => {
  const row = e.target.closest(".opt");
  if (!row) return;
  const select = $("#selEffort");
  select.value = row.dataset.v || "";
  hidePop();
  syncChips();
  toast(select.value ? `强度改为 ${select.value}` : "强度用默认");
});

$("#levelOpts").addEventListener("click", async (e) => {
  const row = e.target.closest(".opt");
  if (!row) return;
  const value = row.dataset.v;
  const select = $("#selLevel");
  if (select.value === value) {
    hidePop();
    return;
  }
  select.value = value;
  hidePop();
  syncChips();
  const bot = currentBot();
  if (!bot) return;
  try {
    await post("/ai/bots", { ...bot, level: value });
    await loadBots();
    syncChips();
    toast(value === "read" ? "档位切到只读" : "档位切到执行");
  } catch (err) {
    $("#hint").textContent = err.message;
  }
});

function bindChip(btn, pop, render) {
  btn.addEventListener("click", (e) => {
    e.stopPropagation();
    if (btn.disabled) return;
    if (openPop === pop) {
      if (Date.now() - popOpenAt < 240) return;
      hidePop();
      return;
    }
    if (render) render();
    btn.classList.add("open");
    showPop(pop, btn, "above");
  });
}

bindChip($("#modelBtn"), $("#modelPop"), null);
bindChip($("#effortBtn"), $("#effortPop"), renderEffortPop);
bindChip($("#levelBtn"), $("#levelPop"), null);

/* 档位浮层打开时把当前值点亮 */
$("#levelBtn").addEventListener("click", () => {
  $$("#levelOpts .opt").forEach((row) => {
    row.classList.toggle("on", row.dataset.v === $("#selLevel").value);
  });
});

/* 原生 select 变了（比如保存 Bot 后回填）也要把 chip 拉齐 */
$("#selEffort").addEventListener("change", syncChips);

/* ---------------- 附件 ---------------- */

let pendingAtts = [];
const MAX_ATTACH_BYTES = 10 * 1024 * 1024;

function buildAttachmentPreview(atts) {
  const box = document.createElement("div");
  box.className = "msg-atts";
  for (const a of atts) {
    if (a.kind === "image") {
      const img = document.createElement("img");
      img.src = attachmentSrc(a);
      img.alt = a.name || "图片";
      img.loading = "lazy";
      box.append(img);
    } else {
      const tag = document.createElement("span");
      tag.className = "msg-file";
      tag.textContent = a.name || "文本文件";
      box.append(tag);
    }
  }
  return box;
}

/* 这一轮 bot 产出的图：挂在正文下面，跟历史回放同一个画法（addMessage 的 atts 分支）。
   图是一张一张到的，所以按 id/url 去重、追加到同一块里，不每来一张就新起一块。 */
function appendTurnAttachments(textEl, list) {
  const atts = (list || []).filter((a) => a && (a.id || a.url));
  if (!atts.length) return;
  const host = textEl.parentElement || textEl;
  let box = host.querySelector(".msg-atts.turn-atts");
  if (!box) {
    box = document.createElement("div");
    box.className = "msg-atts turn-atts";
    host.append(box);
  }
  const have = new Set([...box.children].map((n) => n.dataset.att));
  const fresh = atts.filter((a) => !have.has(a.url || a.id));
  if (!fresh.length) return;
  const preview = buildAttachmentPreview(fresh);
  [...preview.children].forEach((node, i) => {
    node.dataset.att = fresh[i].url || fresh[i].id || "";
    box.append(node);
  });
}

function renderAttachments() {
  const box = $("#attachments");
  box.innerHTML = "";
  box.hidden = pendingAtts.length === 0;
  for (const a of pendingAtts) {
    const chip = document.createElement("span");
    chip.className = "attach-chip";
    chip.title = a.name;
    if (a.kind === "image") {
      const img = document.createElement("img");
      img.src = attachmentSrc(a);
      img.alt = "";
      chip.append(img);
    } else {
      const dot = document.createElement("span");
      dot.className = "attach-dot";
      dot.textContent = "文";
      chip.append(dot);
    }
    const name = document.createElement("span");
    name.className = "attach-name";
    name.textContent = a.name;
    chip.append(name);
    const x = document.createElement("button");
    x.type = "button";
    x.className = "attach-x";
    x.textContent = "×";
    x.title = "移除";
    x.addEventListener("click", () => {
      pendingAtts = pendingAtts.filter((p) => p.id !== a.id);
      renderAttachments();
      syncSend();
    });
    chip.append(x);
    box.append(chip);
  }
  syncSend();
}

async function uploadFiles(files) {
  const bot = currentBot();
  for (const file of files) {
    if (!file) continue;
    const name =
      file.name ||
      (String(file.type || "").startsWith("image/")
        ? `截图-${Date.now()}.png`
        : "attachment.txt");
    if (file.size > MAX_ATTACH_BYTES) {
      $("#hint").textContent = `${name} 超过 10MB，传不了`;
      continue;
    }
    try {
      const res = await fetch(
        `/ai/chat/upload?botId=${encodeURIComponent(bot?.id || "")}&name=${encodeURIComponent(name)}`,
        {
          method: "POST",
          headers: { "Content-Type": "application/octet-stream", ...authHeaders() },
          body: file,
        }
      );
      const data = await res.json().catch(() => ({}));
      if (!res.ok || !data.ok) throw new Error(data.reason || `HTTP ${res.status}`);
      pendingAtts.push({ id: data.id, name: data.name, kind: data.kind, bytes: data.bytes });
      renderAttachments();
      $("#hint").textContent = "";
    } catch (err) {
      $("#hint").textContent = `上传失败：${err.message}`;
    }
  }
}

$("#fileInput").addEventListener("change", async (e) => {
  await uploadFiles(Array.from(e.target.files || []));
  e.target.value = ""; // 清掉，同一个文件还能再选一次
});

// 截图直接 Ctrl+V 贴进来：剪贴板里的图片不会被当文本塞进输入框。
$("#input").addEventListener("paste", (e) => {
  const items = Array.from((e.clipboardData && e.clipboardData.items) || []);
  const files = items
    .filter((item) => item.kind === "file")
    .map((item) => item.getAsFile())
    .filter(Boolean);
  if (!files.length) return;
  e.preventDefault();
  uploadFiles(files);
});

/* ---------------- Markdown 渲染（自写，先转义再拼标签） ---------------- */

const MD_PH = /\u0000(\d+)\u0000/g;


function mdCode(text, lang) {
  const cls = lang ? ` class="language-${lang}"` : "";
  return `<pre class="md-code"><code${cls}>${escapeHtml(text)}</code></pre>`;
}

/* 收集引用式链接定义与脚注定义，返回去掉定义行后的正文 */
function mdCollectDefs(lines, ctx) {
  const keep = [];
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    const fn = line.match(/^ {0,3}\[\^([^\]]+)\]:\s*(.*)$/);
    if (fn) {
      const body = [fn[2]];
      while (i + 1 < lines.length && /^ {2,}\S/.test(lines[i + 1])) body.push(lines[++i].trim());
      ctx.fn[fn[1]] = body.join("\n");
      continue;
    }
    const ref = line.match(/^ {0,3}\[([^\]]+)\]:\s*<?([^\s>]+)>?(?:\s+["'(]([^"')]*)["')])?\s*$/);
    if (ref) {
      ctx.refs[ref[1].toLowerCase()] = { href: ref[2], title: ref[3] || "" };
      continue;
    }
    keep.push(line);
  }
  return keep;
}

function mdRender(src) {
  let whole = String(src ?? "").replace(/\r\n?/g, "\n");
  const wrapped = whole
    .trim()
    .match(/^(`{3,}|~{3,})\s*(?:md|markdown)\s*\n([\s\S]*?)\n?\1\s*$/i);
  if (wrapped) return mdRender(wrapped[2]);

  const ctx = { refs: Object.create(null), fn: Object.create(null), fnOrder: [] };
  const lines = mdCollectDefs(whole.split("\n"), ctx);
  let html = mdBlocks(lines, ctx);

  if (ctx.fnOrder.length) {
    const items = ctx.fnOrder
      .map((id, k) => {
        const back = `<a class="md-fn-back" href="#fnref-${k + 1}">↩</a>`;
        return `<li id="fn-${k + 1}">${mdInline(ctx.fn[id] || "", ctx)}${back}</li>`;
      })
      .join("");
    html += `<div class="md-footnotes"><ol>${items}</ol></div>`;
  }
  return html.trim();
}

function mdBlocks(lines, ctx) {
  const out = [];
  const n = lines.length;
  let i = 0;

  while (i < n) {
    const line = lines[i];

    if (!line.trim()) {
      i++;
      continue;
    }

    /* 围栏代码 */
    let m = line.match(/^\s{0,3}(`{3,}|~{3,})\s*([\w+#.-]*)\s*$/);
    if (m) {
      const fence = m[1];
      const ch = fence[0];
      const lang = (m[2] || "").toLowerCase();
      const close = new RegExp("^\\s{0,3}" + ch + "{" + fence.length + ",}\\s*$");
      const buf = [];
      i++;
      while (i < n && !close.test(lines[i])) buf.push(lines[i++]);
      i++;
      out.push(mdCode(buf.join("\n"), lang));
      continue;
    }

    /* 分割线 */
    if (/^\s{0,3}([-*_])(?:\s*\1){2,}\s*$/.test(line)) {
      out.push("<hr>");
      i++;
      continue;
    }

    /* Setext 标题：下一行是 === 或 --- */
    if (
      line.trim() &&
      !/^\s*\|/.test(line) &&
      i + 1 < n &&
      /^\s{0,3}(=+|-+)\s*$/.test(lines[i + 1])
    ) {
      const lv = lines[i + 1].trim()[0] === "=" ? 1 : 2;
      out.push(`<h${lv}>${mdInline(line.trim(), ctx)}</h${lv}>`);
      i += 2;
      continue;
    }

    /* ATX 标题 */
    m = line.match(/^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$/);
    if (m) {
      const lv = Math.min(m[1].length, 6);
      out.push(`<h${lv}>${mdInline(m[2], ctx)}</h${lv}>`);
      i++;
      continue;
    }

    /* 表格 */
    if (
      line.includes("|") &&
      i + 1 < n &&
      /^[\s|:-]*-[\s|:-]*$/.test(lines[i + 1]) &&
      lines[i + 1].includes("-")
    ) {
      const head = mdCells(line);
      const aligns = mdCells(lines[i + 1]).map((c) => {
        const l = c.startsWith(":");
        const r = c.endsWith(":");
        return l && r ? "center" : r ? "right" : l ? "left" : "";
      });
      i += 2;
      const rows = [];
      while (i < n && lines[i].includes("|") && lines[i].trim()) rows.push(mdCells(lines[i++]));
      const cell = (tag, text, k) =>
        `<${tag}${aligns[k] ? ` style="text-align:${aligns[k]}"` : ""}>${mdInline(text || "", ctx)}</${tag}>`;
      out.push(
        `<div class="md-table"><table><thead><tr>${head.map((c, k) => cell("th", c, k)).join("")}</tr></thead>` +
          `<tbody>${rows
            .map((r) => `<tr>${head.map((_, k) => cell("td", r[k], k)).join("")}</tr>`)
            .join("")}</tbody></table></div>`
      );
      continue;
    }

    /* 引用 */
    if (/^\s{0,3}>/.test(line)) {
      const buf = [];
      while (i < n) {
        const cur = lines[i];
        if (/^\s{0,3}>/.test(cur)) {
          buf.push(cur.replace(/^\s{0,3}>\s?/, ""));
          i++;
          continue;
        }
        if (!cur.trim()) break;
        if (/^\s{0,3}(#{1,6}\s|`{3,}|~{3,})/.test(cur)) break;
        if (/^\s*([-*+]|\d+[.)])\s+/.test(cur)) break;
        if (/^\s{0,3}([-*_])(?:\s*\1){2,}\s*$/.test(cur)) break;
        if (
          cur.includes("|") &&
          i + 1 < n &&
          /^[\s|:-]*-[\s|:-]*$/.test(lines[i + 1]) &&
          lines[i + 1].includes("-")
        )
          break;
        buf.push(cur);
        i++;
      }
      out.push(`<blockquote>${mdBlocks(buf, ctx)}</blockquote>`);
      continue;
    }

    /* 列表 */
    if (/^\s*([-*+]|\d+[.)])\s+/.test(line)) {
      const res = mdList(lines, i, ctx);
      out.push(res[0]);
      i = res[1];
      continue;
    }

    /* 缩进代码块 */
    if (/^( {4}|\t)/.test(line)) {
      const buf = [];
      while (i < n && (/^( {4}|\t)/.test(lines[i]) || !lines[i].trim())) {
        if (!lines[i].trim() && i + 1 < n && !/^( {4}|\t)/.test(lines[i + 1])) break;
        buf.push(lines[i].replace(/^( {4}|\t)/, ""));
        i++;
      }
      out.push(mdCode(buf.join("\n"), ""));
      continue;
    }

    /* 段落 */
    const buf = [];
    while (i < n && lines[i].trim()) {
      const cur = lines[i];
      if (buf.length) {
        if (/^\s{0,3}(#{1,6}\s|>|`{3,}|~{3,})/.test(cur)) break;
        if (/^\s*([-*+]|\d+[.)])\s+/.test(cur)) break;
        if (/^\s{0,3}([-*_])(?:\s*\1){2,}\s*$/.test(cur)) break;
        if (/^\s{0,3}(=+|-+)\s*$/.test(cur)) break;
        if (
          cur.includes("|") &&
          i + 1 < n &&
          /^[\s|:-]*-[\s|:-]*$/.test(lines[i + 1]) &&
          lines[i + 1].includes("-")
        )
          break;
      }
      buf.push(cur);
      i++;
    }
    out.push(`<p>${mdInline(buf.join("\n"), ctx)}</p>`);
  }

  return out.join("");
}

function mdList(lines, start, ctx) {
  const base = lines[start].match(/^(\s*)([-*+]|\d+[.)])\s+/);
  const baseIndent = base[1].replace(/\t/g, "    ").length;
  const ordered = /\d/.test(base[2]);
  const items = [];
  let i = start;

  while (i < lines.length) {
    const cur = lines[i];
    const mm = cur.match(/^(\s*)([-*+]|\d+[.)])\s+(.*)$/);
    if (!mm) break;
    const ind = mm[1].replace(/\t/g, "    ").length;
    if (ind < baseIndent) break;
    if (ind > baseIndent) break;
    if (/\d/.test(mm[2]) !== ordered) break;

    const contentIndent = baseIndent + mm[2].length + 1;
    const body = [mm[3]];
    i++;

    while (i < lines.length) {
      const c = lines[i];
      if (!c.trim()) {
        const next = lines[i + 1] || "";
        const nextInd = (next.match(/^(\s*)/)[1] || "").replace(/\t/g, "    ").length;
        const nextIsItem = /^(\s*)([-*+]|\d+[.)])\s+/.test(next);
        if (next.trim() && (nextInd > baseIndent || nextIsItem)) {
          body.push("");
          i++;
          continue;
        }
        break;
      }
      const cInd = (c.match(/^(\s*)/)[1] || "").replace(/\t/g, "    ").length;
      if (cInd >= contentIndent) {
        body.push(c.slice(Math.min(cInd - contentIndent, c.length)));
        i++;
        continue;
      }
      if (/^(\s*)([-*+]|\d+[.)])\s+/.test(c)) break;
      if (/^\s{0,3}(#{1,6}\s|>|`{3,}|~{3,})/.test(c)) break;
      if (/^\s{0,3}([-*_])(?:\s*\1){2,}\s*$/.test(c)) break;
      body.push(c.trim());
      i++;
    }
    items.push(body);
  }

  const tag = ordered ? "ol" : "ul";
  const html = items
    .map((body) => {
      let text = body.join("\n");
      let check = "";
      const tm = text.match(/^\[([ xX])\]\s+([\s\S]*)$/);
      if (tm) {
        check = `<span class="md-check${tm[1].toLowerCase() === "x" ? " on" : ""}"></span>`;
        text = tm[2];
      }
      let inner = mdBlocks(text.split("\n"), ctx);
      const single = inner.match(/^<p>([\s\S]*)<\/p>$/);
      if (single) inner = single[1];
      return `<li${check ? ' class="md-task"' : ""}>${check}${inner}</li>`;
    })
    .join("");

  return [`<${tag}>${html}</${tag}>`, i];
}

function mdCells(line) {
  let s = line.trim();
  if (s.startsWith("|")) s = s.slice(1);
  if (s.endsWith("|")) s = s.slice(0, -1);
  return s.split("|").map((c) => c.trim());
}

function mdInline(src, ctx) {
  const slots = [];
  const keep = (html) => {
    slots.push(html);
    return "\u0000" + (slots.length - 1) + "\u0000";
  };

  let s = escapeHtml(src);

  /* 反斜杠转义 */
  s = s.replace(/\\([\\`*_{}\[\]()#+\-.!~|>&])/g, (_, c) => keep(c));

  /* 行内代码（支持多反引号） */
  s = s.replace(/(`+)([^`]|[\s\S]*?[^`])\1(?!`)/g, (mm, tick, code) => {
    if (!String(code).trim()) return mm;
    return keep("<code>" + String(code).trim() + "</code>");
  });

  /* 图片 */
  s = s.replace(/!\[([^\]\n]*)\]\(\s*([^\s)]+)(?:\s+(?:&quot;|["'])([^&"'\)]*)(?:&quot;|["']))?\s*\)/g, (_, alt, url, title) => {
    // 同源的图（/ai/uploads、/ai/assets）也走 mediaUrl 带上票：登录门开着时
    // 裸 src 一律 401，bot 自己写 ![](/ai/uploads/x) 就会是破图。
    const src = url.startsWith("/ai/") && !url.includes("?") ? mediaUrl(url) : url;
    return keep(
      `<img src="${src}" alt="${alt}"${title ? ` title="${title}"` : ""} loading="lazy" decoding="async">`
    );
  });

  /* 行内链接 */
  s = s.replace(
    /\[([^\]\n]+)\]\(\s*([^\s)]+)(?:\s+(?:&quot;|["'])([^&"'\)]*)(?:&quot;|["']))?\s*\)/g,
    (_, text, url, title) =>
      keep(
        `<a href="${url}"${title ? ` title="${title}"` : ""} target="_blank" rel="noreferrer">${mdInline(text, ctx)}</a>`
      )
  );

  /* 引用式链接 [text][id] / [id] */
  s = s.replace(/\[([^\]\n]+)\]\[([^\]\n]*)\]/g, (mm, text, id) => {
    const def = ctx.refs[(id || text).toLowerCase()];
    if (!def) return mm;
    return keep(
      `<a href="${def.href}"${def.title ? ` title="${def.title}"` : ""} target="_blank" rel="noreferrer">${mdInline(text, ctx)}</a>`
    );
  });
  s = s.replace(/(^|[^!\\])\[([^\]\n^]+)\](?!\()/g, (mm, lead, text) => {
    const def = ctx.refs[text.toLowerCase()];
    if (!def) return mm;
    return lead + keep(
      `<a href="${def.href}"${def.title ? ` title="${def.title}"` : ""} target="_blank" rel="noreferrer">${mdInline(text, ctx)}</a>`
    );
  });

  /* 脚注引用 */
  s = s.replace(/\[\^([^\]]+)\]/g, (_, id) => {
    if (!ctx.fn[id]) return "";
    ctx.fnOrder.push(id);
    const k = ctx.fnOrder.length;
    return keep(`<sup class="md-fn"><a href="#fn-${k}" id="fnref-${k}">${k}</a></sup>`);
  });

  /* 自动链接 <url> */
  s = s.replace(/&lt;(https?:\/\/[^\s&]+|mailto:[^\s&]+)&gt;/g, (_, url) =>
    keep(
      `<a href="${url}" target="_blank" rel="noreferrer">${url.replace(/^mailto:/, "")}</a>`
    )
  );

  /* 裸链接 */
  s = s.replace(/(^|[\s>（(])(https?:\/\/[^\s<)）]+)/g, (_, lead, url) =>
    lead + keep(`<a href="${url}" target="_blank" rel="noreferrer">${url}</a>`)
  );

  /* 强调 */
  s = s.replace(/\*\*\*([^*\n]+)\*\*\*/g, "<strong><em>$1</em></strong>");
  s = s.replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>");
  s = s.replace(/(^|[^*\w])\*([^*\n]+)\*(?!\*)/g, "$1<em>$2</em>");
  s = s.replace(/(^|[^\w])__([^_\n]+)__(?!\w)/g, "$1<strong>$2</strong>");
  s = s.replace(/(^|[^\w])_([^_\n]+)_(?!\w)/g, "$1<em>$2</em>");
  s = s.replace(/~~([^~\n]+)~~/g, "<del>$1</del>");

  /* 换行（段内单个换行按软换行处理，行尾两空格或 \ 为硬换行） */
  s = s.replace(/ {2,}\n/g, "<br>").replace(/\\\n/g, "<br>").replace(/\n/g, "<br>");

  s = s.replace(MD_PH, (_, k) => slots[+k] ?? "");
  return s;
}

let mdQueue = new Set();
let mdFrame = 0;

function paintMd(el) {
  el.innerHTML = mdRender(el._raw || "");
  highlightIn(el);
  // 正在写的那条：光标要贴在最后一行文字末尾，不能另起一行。
  const w = el._work;
  if (w && w.running) {
    const last = el.lastElementChild;
    const inlineSafe = last && /^(P|PRE|LI|H1|H2|H3|H4|H5|H6|BLOCKQUOTE|TD)$/.test(last.tagName);
    (inlineSafe ? last : el).append(w.caret);
  }
}

/* 代码块上色：highlight.js 本地内置，离线可用 */
function highlightIn(root) {
  if (typeof hljs === "undefined") return;
  const blocks = root.querySelectorAll("pre.md-code code:not([data-hl])");
  blocks.forEach((code) => {
    code.dataset.hl = "1";
    const raw = code.textContent;
    if (raw.length > 40000) return;
    try {
      hljs.highlightElement(code);
    } catch {
      /* 高亮失败不影响正文 */
    }
  });
}

function setMd(el, raw) {
  el._raw = raw || "";
  paintMd(el);
}

function streamMd(el, chunk) {
  el._raw = (el._raw || "") + chunk;
  mdQueue.add(el);
  if (!mdFrame) {
    mdFrame = requestAnimationFrame(() => {
      mdFrame = 0;
      mdQueue.forEach((node) => {
        if (node.isConnected) paintMd(node);
      });
      mdQueue.clear();
      scrollBottom();
    });
  }
}

/* ---------------- 会话 ---------------- */

/* 系统代发的长块有两类：后台 worker 的收工摘要、别的 bot 留话（带整段正文和
   回信写法）。两类都可能很长，默认都收起成「标题 + 每条一行」，要看全文自己
   点开，不让它一进来就糊满一屏。 */
const WORKER_NOTICE = /^\s*\[后台\s*worker\s*回报/;
const INBOX_NOTICE = /^\s*\[别的\s*bot\s*给你留了话/;

function clipText(text, n) {
  const s = String(text || "");
  return s.length > n ? s.slice(0, n).trimEnd() + "…" : s;
}

/* 收起形态：标题一行 + 每条一行摘要 + 「展开全文」。worker 回报和 inbox 共用。 */
function renderCollapsedNotice(bubble, head, rows, fullText) {
  const headEl = document.createElement("div");
  headEl.className = "notice-head";
  headEl.textContent = head;

  const list = document.createElement("div");
  list.className = "notice-list";
  for (const row of rows) {
    const el = document.createElement("div");
    el.className = "notice-row";
    el.textContent = clipText(row, 68);
    list.append(el);
  }
  if (!rows.length) list.hidden = true;

  const full = document.createElement("div");
  full.className = "notice-full";
  full.textContent = fullText;
  full.hidden = true;

  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = "notice-toggle";
  btn.textContent = "展开全文";
  btn.addEventListener("click", () => {
    const open = !full.hidden;
    full.hidden = open;
    list.hidden = !open || !rows.length;
    btn.textContent = open ? "展开全文" : "收起";
    if (!open) scrollBottom();
  });

  bubble.append(headEl, list, full, btn);
}

function renderWorkerNotice(bubble, text) {
  const lines = String(text || "").split("\n");
  const head = (lines.shift() || "").trim();
  const rows = [];
  for (const raw of lines) {
    const line = raw.trim();
    if (!line) continue;
    if (/^[-·]\s*worker-/.test(line)) rows.push(line.replace(/^[-·]\s*/, ""));
  }
  renderCollapsedNotice(bubble, head, rows, lines.join("\n").trim());
}

/* 别的 bot 留话：每条以「- 谁 干了什么（msg=…，线=…）：主题」开头，下面跟着
   正文和回信写法。收起时每条只留一行，顺手把 msg/线 那截噪音去掉。 */
function renderInboxNotice(bubble, text) {
  const lines = String(text || "").split("\n");
  const head = (lines.shift() || "").trim();
  const rows = [];
  for (const raw of lines) {
    const m = /^-\s+(.*)$/.exec(raw);
    if (!m) continue;
    rows.push(m[1].replace(/（msg=[^）]*）/, "").trim());
  }
  renderCollapsedNotice(bubble, head, rows, lines.join("\n").trim());
}

function addMessage(role, text, atts, who, synthetic) {
  const wrap = document.createElement("div");
  wrap.className = role === "user" ? "msg me" : "msg ai";
  let textEl = null;

  if (role === "user") {
    const bubble = document.createElement("div");
    // synthetic：系统代发的那句（新建 Bot 的首轮开场），画灰，不能看着像主人说的。
    bubble.className = synthetic ? "bubble sys" : "bubble";
    if (synthetic && WORKER_NOTICE.test(text || "")) {
      // 后台 worker 的回报是一整段收工摘要，铺开会糊满一屏：默认只留标题 +
      // 每个 worker 一行，要看全文自己点开。
      renderWorkerNotice(bubble, text || "");
    } else if (synthetic && INBOX_NOTICE.test(text || "")) {
      // 别的 bot 留的话同样带整段正文和回信写法：默认只留标题 + 每条一行。
      renderInboxNotice(bubble, text || "");
    } else {
      bubble.textContent = text || "";
      if (atts && atts.length) bubble.append(buildAttachmentPreview(atts));
    }
    wrap.append(bubble);
  } else {
    // who：接力过来发言的另一个 Bot。不给就是当前这个会话的 Bot。
    const bot = who || currentBot();
    const av = document.createElement("span");
    av.className = "av " + botAvatarClass(bot);
    av.textContent = initial(bot?.name);

    const body = document.createElement("div");
    body.className = "msg-body";
    const name = document.createElement("div");
    name.className = "msg-name";
    name.textContent = bot?.name || "Bot";

    textEl = document.createElement("div");
    textEl.className = "msg-text";
    setMd(textEl, text || "");

    body.append(name, textEl);
    if (atts && atts.length) body.append(buildAttachmentPreview(atts));
    wrap.append(av, body);
  }

  $("#messages").append(wrap);
  scrollBottom();
  updateJumpLatest();
  return textEl;
}

async function loadHistory() {
  const bot = currentBot();
  if (!bot) return;
  const botId = bot.id;
  liveBubble = null;
  try {
    const data = await api(`/ai/sessions?botId=${encodeURIComponent(botId)}`);
    if (state.currentId !== botId) return; // 等待期间已切走，旧历史不覆盖新视图
    const rows = data.messages || [];
    state.history = rows;
    if (!rows.length) {
      // 首轮还在跑（新建 Bot 系统刚代发了开场）：别说「从这里开始」，它马上自己开口。
      $("#messages").innerHTML = emptyBlock(
        bot.firstRun ? `正在初始化 ${bot.name}，它先开口。` : `和 ${bot.name} 的第一句话，从这里开始。`
      );
      updateJumpLatest();
      return;
    }
    $("#messages").innerHTML = "";
    state.batching = true;
    try {
      for (const row of rows) {
        // author 是接力过来发言的另一个 Bot；按名字找回它的身份拿头像配色。
        const who = row.author
          ? state.bots.find((b) => b.name === row.author) || { id: "", name: row.author }
          : null;
        const el = addMessage(row.role === "user" ? "user" : "assistant", row.text || "", row.attachments || [], who, row.synthetic);
        // 这一轮的过程：气泡顶部一行，默认收起，点开才去拉工具调用和思考。
        if (row.role !== "user" && row.chatId) attachHistoryWork(el, row.chatId, row.toolCount || 0);
      }
    } finally {
      state.batching = false;
    }
    pinToBottom();
  } catch (err) {
    if (state.currentId !== botId) return;
    $("#messages").innerHTML = `<div class="err">读取会话失败：${err.message}</div>`;
  }
}

/* ---------------- SSE ---------------- */

async function readStream(response, onEvent) {
  const reader = response.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buffer = "";
  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    let idx;
    while ((idx = buffer.indexOf("\n\n")) >= 0) {
      const chunk = buffer.slice(0, idx);
      buffer = buffer.slice(idx + 2);
      for (const line of chunk.split("\n")) {
        if (!line.startsWith("data: ")) continue;
        try {
          onEvent(JSON.parse(line.slice(6)));
        } catch {
          /* 半包/非 JSON 一律跳过 */
        }
      }
    }
  }
}

/* ---------------- 运行态：一条流、后端为准 ---------------- */

/* 这一层是「切页面/最小化回来」的根：运行态不放在视图里。
   规则只有三条：
   1. 全前端同一时刻最多一条对话流（state.live），切走就掉读者，不碰后端那一轮；
   2. 每一轮的真相在后端（live + 日志），回来时先问 live，再按 after=seq 接；
   3. 视图随时可以整块拆掉重建，重建的顺序固定：历史 → 接流。 */

function convKey() {
  if (state.currentGroupId) return `group:${state.currentGroupId}`;
  if (state.currentId) return `bot:${state.currentId}`;
  return "";
}

function runOf(key) {
  if (!key) return { chatId: null, running: false, lastSeq: 0 };
  if (!state.runs[key]) state.runs[key] = { chatId: null, running: false, lastSeq: 0 };
  return state.runs[key];
}

function botRunning(botId) {
  // 真相在后端：/ai/bots 的 running。本地 state.runs 只是给「当前这一轮」垫底的，
  // 以前只信它，切走再回来的那一轮会一直显示「运行中」——那是假的。
  if (state.runningBots.has(botId)) return true;
  if (botId === state.currentId && state.running) return true;
  return false;
}

function botById(id) {
  return state.bots.find((b) => b.id === id) || null;
}

/* 掉读者。后端那一轮是独立 task，少了读者只是少了个看客。 */
function closeLive() {
  const live = state.live;
  state.live = null;
  if (!live) return;
  live.ctrl.abortedBySwitch = true;
  try {
    live.ctrl.abort();
  } catch {
    /* 已经断了 */
  }
}

/* 把某一轮接回当前视图。after=0 时后端先给 snapshot（整段正文），再收增量。 */
async function openLive(key, chatId, after = 0) {
  if (!key || !chatId) return;
  const cur = state.live;
  if (cur && cur.key === key && cur.chatId === chatId) return;
  closeLive();
  hideStatus();
  liveBubble = null;
  const ctrl = new AbortController();
  state.live = { key, chatId, ctrl };
  const run = runOf(key);
  run.running = true;
  run.chatId = chatId;
  setRunning(true);
  let dropped = false;
  try {
    const res = await fetch(
      `/ai/chat/stream?chatId=${encodeURIComponent(chatId)}&after=${after}`,
      { signal: ctrl.signal, headers: { ...authHeaders() } }
    );
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    await readStream(res, (ev) => {
      if (!state.live || state.live.ctrl !== ctrl) return; // 已经切走：一律丢弃
      if (ev.seq) run.lastSeq = Math.max(run.lastSeq || 0, Number(ev.seq) || 0);
      // 接回时看到收尾：把这一轮的正文补进本地历史（复制/导出要用），不动已画好的气泡。
      if (ev.type === "done" && ev.text && (!state.history.length || state.history[state.history.length - 1].role !== "assistant")) {
        state.history.push({ role: "assistant", text: ev.text });
      }
      handleEvent(ev);
    });
  } catch (err) {
    dropped = err.name !== "AbortError";
    if (dropped) $("#hint").textContent = `接回失败：${err.message}`;
  } finally {
    if (state.live && state.live.ctrl === ctrl) {
      state.live = null;
      if (convKey() === key) {
        hideStatus();
        liveBubble = null;
      }
    }
    // 流正常读完 = 这一轮确实收尾了（日志到头了）：把运行态收回空闲。
    // 网络断掉则保持 running，交给下面的对账把它接回来。
    if (!ctrl.abortedBySwitch && !dropped) {
      run.running = false;
      run.chatId = null;
      if (convKey() === key) setRunning(false);
      // 收尾了：侧栏跟着后端走（本地那点运行态不算数）。
      syncRunningBots();
    }
    // 此刻还在 syncRunning 里面（syncing 标记未清），隔一拍再对账。
    setTimeout(() => syncRunning({ quiet: true }), 300);
  }
}

/* 问后端：这一轮还在不在跑。这条函数是所有「回来」的唯一入口。 */
async function syncRunning({ quiet = false } = {}) {
  const key = convKey();
  if (!key || state.currentGroupId) return; // 群聊另一条路（准备移除）
  if (state.busy) return; // 本地刚提交，等它自己落
  if (state.syncing) return;
  state.syncing = true;
  const botId = state.currentId;
  try {
    const live = await api(`/ai/chat/live?botId=${encodeURIComponent(botId)}`);
    if (convKey() !== key) return; // 等待期间切走了
    const run = runOf(key);
    const cur = state.live;
    if (cur && cur.key === key && (!cur.chatId || cur.chatId === live.chatId)) {
      // 这一轮本来就是我们在看：别自己把自己的流掐了再重连一遍。
      if (live.running) run.running = true;
      return;
    }
    if (live.running && live.chatId) {
      run.running = true;
      // 后端说还在跑：接回到「已经说出来的那一截」后面（after=0 由后端补快照）。
      await openLive(key, live.chatId, 0);
      return;
    }
    const wasRunning = run.running || Boolean(state.live) || state.running;
    run.running = false;
    run.chatId = null;
    if (wasRunning) {
      // 这一轮确实收尾了（或后端重启把它清了）：收尾，把最终正文从历史里补回来。
      closeLive();
      hideStatus();
      liveBubble = null;
      setRunning(false);
      await loadHistory();
    }
  } catch {
    /* 后端刚起 / 网络抖：下次 sync 再说，不把界面搞成错误页 */
  } finally {
    state.syncing = false;
  }
}

/* 会话与草稿：换机器/关窗口都还在，回来接着打。 */
const DRAFT_KEY = "multibot.drafts";
const LAST_KEY = "multibot.last";
const drafts = (() => {
  try {
    return JSON.parse(localStorage.getItem(DRAFT_KEY) || "{}") || {};
  } catch {
    return {};
  }
})();

function rememberDraft() {
  const key = convKey();
  if (!key) return;
  const value = $("#input").value;
  if (value && value.trim()) drafts[key] = value;
  else delete drafts[key];
  try {
    localStorage.setItem(DRAFT_KEY, JSON.stringify(drafts));
  } catch {
    /* 存不下就算了，不影响对话 */
  }
}

function restoreDraft(key) {
  const input = $("#input");
  input.value = (key && drafts[key]) || "";
  autoGrow();
  syncSend();
}

function rememberLast(key) {
  try {
    localStorage.setItem(LAST_KEY, key || "");
  } catch {
    /* 同上 */
  }
}

function preferredKey() {
  try {
    return localStorage.getItem(LAST_KEY) || "";
  } catch {
    return "";
  }
}


/* ---------------- 一轮对话 ---------------- */

function setRunning(on) {
  state.running = on;
  $("#btnStop").hidden = !on;
  $("#btnSend").disabled = on;
  $("#input").disabled = on;
  if (!on) {
    syncSend();
    renderBots();
  }
}

let statusEl = null;
let statusTimer = 0;
let statusBase = "";
let statusAt = 0;
let liveBubble = null; // 本轮正在写的那条回答：靠变量记住，不靠 DOM 选择器猜

function paintStatus() {
  if (!statusEl) return;
  const sec = Math.floor((Date.now() - statusAt) / 1000);
  statusEl.textContent = sec >= 2 ? `${statusBase} · ${sec}s` : statusBase;
}

/* 状态条上的秒数只用来「显示已经等了多久」。切回来时以服务端给的静默秒数为基线，
   不然每次重连都从 0 数起，看起来像倒退了（其实那一轮一直没停）。 */
function showStatus(text, sinceSec) {
  if (!statusEl) {
    statusEl = document.createElement("div");
    statusEl.className = "status";
    $("#messages").append(statusEl);
  }
  if (statusBase !== text) {
    statusBase = text;
    statusAt = Date.now() - Math.max(0, Number(sinceSec) || 0) * 1000;
  }
  paintStatus();
  if (!statusTimer) statusTimer = setInterval(paintStatus, 1000);
  scrollBottom();
}

function hideStatus() {
  if (statusTimer) {
    clearInterval(statusTimer);
    statusTimer = 0;
  }
  statusBase = "";
  if (statusEl) statusEl.remove();
  statusEl = null;
}

/* ---------------- 气泡里的过程区 ---------------- */
// 过程不进正文：正文只装这一轮的回答，工具和思考折进同一个气泡顶部的过程区。
// 跑着是一行会动的状态（● 正在调用工具 · 12s），跑完换成「已处理 1 分 23 秒」；
// 第二行只报数（已使用工具 12 条 · 已读取 3 个文件），点「明细」才逐条展开。
// 这样一轮永远是一条气泡：不会被一串工具卡片劈成几段，也不用等整轮结束才知道它在干什么。
const PHASE_IDLE = "思考中";

/** 83s → 1 分 23 秒；不足 1 秒也显示 1 秒，别让人看见「已处理 0 秒」。 */
function fmtElapsed(ms) {
  const total = Math.max(1, Math.round((Number(ms) || 0) / 1000));
  if (total < 60) return `${total} 秒`;
  return `${Math.floor(total / 60)} 分 ${total % 60} 秒`;
}

function fmtToolMs(ms) {
  if (typeof ms !== "number" || ms < 0) return "";
  return ms >= 1000 ? `${(ms / 1000).toFixed(1)}s` : `${Math.round(ms)}ms`;
}

/** 从工具明细里认出读过的文件：带路径或带扩展名才算，不猜。 */
function readFiles(rows) {
  const out = new Set();
  for (const row of rows) {
    const detail = (row.detail || "").trim();
    if (!detail) continue;
    const looksLikePath = /[\\/]/.test(detail) || /\.[a-z0-9]{1,6}\s*$/i.test(detail);
    const isReader = /read|cat|open|view|grep|glob|list|ls\b/i.test(row.name || "");
    if (!looksLikePath && !isReader) continue;
    if (!/\.[a-z0-9]{1,6}\b/i.test(detail)) continue;
    out.add(detail);
  }
  return [...out];
}

/** 取（或就地建）这条气泡的过程区。正文节点是 textEl，过程区插在它上面。 */
function workOf(textEl) {
  if (!textEl) return null;
  if (textEl._work) return textEl._work;
  const body = textEl.parentElement;
  const root = document.createElement("div");
  root.className = "work";

  const status = document.createElement("button");
  status.type = "button";
  status.className = "work-status";
  status.dataset.running = "false";
  const dot = document.createElement("span");
  dot.className = "work-dot";
  dot.hidden = true;
  const label = document.createElement("span");
  label.className = "work-label";
  const toggle = document.createElement("span");
  toggle.className = "work-toggle";
  toggle.textContent = "明细";
  toggle.hidden = true;
  status.append(dot, label, toggle);

  const summary = document.createElement("p");
  summary.className = "work-summary";
  summary.hidden = true;
  const rule = document.createElement("hr");
  rule.className = "work-rule";

  const detail = document.createElement("div");
  detail.className = "work-detail";
  detail.hidden = true;

  const think = document.createElement("details");
  think.className = "work-think";
  think.hidden = true;
  const thinkHead = document.createElement("summary");
  thinkHead.textContent = "思考过程";
  const thinkBody = document.createElement("pre");
  thinkBody.className = "work-think-body";
  think.append(thinkHead, thinkBody);

  const tools = document.createElement("ul");
  tools.className = "work-tools";
  detail.append(think, tools);

  // 正文末尾的光标：正在写的时候才挂（位置由 paintMd 贴到最后一行），收尾就摘掉。
  const caret = document.createElement("span");
  caret.className = "caret";
  caret.textContent = "▍";
  caret.hidden = true;

  body.insertBefore(root, textEl);
  if (!textEl.textContent) textEl.append(caret);

  const w = {
    root, status, dot, label, toggle, summary, rule, detail, think, thinkHead, thinkBody,
    tools, caret, rows: [], open: false, running: false, base: "", at: 0, timer: 0,
  };
  root.hidden = true;
  root.append(status, summary, rule, detail);

  status.addEventListener("click", () => {
    if (!w.hasDetail) return;
    w.open = !w.open;
    detail.hidden = !w.open;
    root.dataset.open = w.open ? "true" : "false";
    toggle.textContent = w.open ? "收起" : "明细";
    scrollBottom();
  });

  textEl._work = w;
  return w;
}

function workPaint(w) {
  if (!w || !w.running) return;
  const sec = Math.floor((Date.now() - w.at) / 1000);
  w.label.textContent = sec >= 2 ? `${w.base} · ${sec}s` : w.base;
}

/** 跑着：换文案、开脉冲点、继续数秒。 */
function workRunning(w, text, sinceSec) {
  if (!w) return;
  w.root.hidden = false;
  w.base = String(text || w.base || PHASE_IDLE);
  w.at = Date.now() - Math.max(0, Number(sinceSec) || 0) * 1000;
  w.running = true;
  w.status.dataset.running = "true";
  w.dot.hidden = false;
  w.caret.hidden = false;
  workPaint(w);
  if (!w.timer) w.timer = setInterval(() => workPaint(w), 1000);
}

/** 收尾：停秒、摘点、换「已处理 N 秒」。 */
function workFinish(w, ms, failed) {
  if (!w) return;
  w.root.hidden = false;
  if (w.timer) {
    clearInterval(w.timer);
    w.timer = 0;
  }
  w.running = false;
  w.status.dataset.running = "false";
  w.dot.hidden = true;
  w.caret.hidden = true;
  w.caret.remove();
  if (typeof ms === "number" && ms >= 0) {
    w.label.textContent = `已处理 ${fmtElapsed(ms)}` + (failed ? " · 失败" : "");
    w.hasStatus = true;
  } else if (failed) {
    w.label.textContent = `${w.base || "这一轮"} · 失败`;
    w.hasStatus = true;
  } else {
    w.label.textContent = w.base;
  }
}

/** 一行汇总：只报数，逐条留在明细里。 */
function paintWorkSummary(w) {
  const files = readFiles(w.rows);
  const parts = [];
  if (w.rows.length) parts.push(`已使用工具 ${w.rows.length} 条`);
  if (files.length) parts.push(`已读取 ${files.length} 个文件`);
  w.summary.textContent = parts.join(" · ");
  w.summary.hidden = parts.length === 0;
}

function paintDetailToggle(w) {
  w.hasDetail = w.rows.length > 0 || !w.think.hidden;
  w.toggle.hidden = !w.hasDetail;
  w.status.disabled = !w.hasDetail;
}

function toolRowNode(name, summary) {
  const li = document.createElement("li");
  li.className = "work-tool";
  li.dataset.state = "running";
  li.dataset.name = name;
  const glyph = document.createElement("span");
  glyph.className = "work-tool-glyph";
  glyph.textContent = "…";
  const n = document.createElement("span");
  n.className = "work-tool-name";
  n.textContent = name;
  const d = document.createElement("span");
  d.className = "work-tool-detail";
  d.textContent = summary || "";
  const m = document.createElement("span");
  m.className = "work-tool-ms";
  li.append(glyph, n, d, m);
  return li;
}

/** 一次工具调用：running 加一行，ok/error 把还在跑的那行收尾（带耗时）。 */
function workTool(w, ev) {
  if (!w) return;
  const name = ev.name || ev.tool || "调用";
  if ((ev.status || "running") === "running") {
    const li = toolRowNode(name, ev.summary);
    w.tools.append(li);
    w.rows.push({ name, detail: ev.summary || "", state: "running", ms: null });
    li._row = w.rows[w.rows.length - 1];
    workRunning(w, `正在调用 ${name}`);
  } else {
    const li = [...w.tools.querySelectorAll(".work-tool")]
      .reverse()
      .find((node) => node.dataset.state === "running" && node.dataset.name === name);
    const state = ev.status === "error" ? "error" : "ok";
    if (li) {
      li.dataset.state = state;
      li.querySelector(".work-tool-glyph").textContent = state === "ok" ? "✓" : "✕";
      li.querySelector(".work-tool-ms").textContent = fmtToolMs(ev.ms);
      if (ev.summary) li.querySelector(".work-tool-detail").textContent = ev.summary;
      if (li._row) {
        li._row.state = state;
        li._row.ms = typeof ev.ms === "number" ? ev.ms : null;
        if (ev.summary) li._row.detail = ev.summary;
      }
    } else {
      // 配不上的收尾事件（跨轮 / 重启续上）：单独落一行，别吞掉。
      const solo = toolRowNode(name, ev.summary);
      solo.dataset.state = state;
      solo.querySelector(".work-tool-glyph").textContent = state === "ok" ? "✓" : "✕";
      solo.querySelector(".work-tool-ms").textContent = fmtToolMs(ev.ms);
      w.tools.append(solo);
      w.rows.push({ name, detail: ev.summary || "", state, ms: ev.ms });
    }
  }
  paintWorkSummary(w);
  paintDetailToggle(w);
  scrollBottom();
}

/** 思考块：一轮合成一段，点开才看。 */
function workReasoning(w, piece) {
  if (!w || !piece) return;
  w.think.hidden = false;
  w.thinkBody.textContent = (w.thinkBody.textContent || "") + piece;
  w.thinkHead.textContent = `思考过程 · ${w.thinkBody.textContent.length} 字`;
  paintDetailToggle(w);
}

/** 把后端 /ai/chat/process 的结构铺进过程区（思考和逐条工具）。 */
function renderProcess(w, proc) {
  if (!w || !proc) return;
  if (proc.reasoning) {
    w.think.hidden = false;
    w.thinkBody.textContent = proc.reasoning;
    w.thinkHead.textContent = `思考过程 · ${proc.reasoning.length} 字`;
  }
  for (const g of proc.tools || []) {
    const items = g.items || [];
    // 日志里每次调用有两条记录：running 一条、收尾一条。按先来后到配对，
    // 收尾的那条就是这条调用的结果，前面那条空壳丢掉 —— 否则会永远挂着「… 还在跑」。
    const waiting = [];
    const skip = new Set();
    items.forEach((it, idx) => {
      if ((it.state || "running") === "running") waiting.push(idx);
      else if (waiting.length) skip.add(waiting.shift());
    });
    items.forEach((it, idx) => {
      if (skip.has(idx)) return;
      const li = toolRowNode(g.name, it.summary);
      const state = it.state || "ok";
      li.dataset.state = state;
      li.querySelector(".work-tool-glyph").textContent =
        state === "error" ? "✕" : state === "running" ? "…" : "✓";
      li.querySelector(".work-tool-ms").textContent = fmtToolMs(it.ms);
      w.tools.append(li);
      w.rows.push({ name: g.name, detail: it.summary || "", state, ms: it.ms });
    });
  }
  paintWorkSummary(w);
  paintDetailToggle(w);
}

/** 断线/刷新接回一轮在跑的过程中：把这一轮已经发生的思考与工具补回来。 */
async function seedWork(chatId) {
  if (!chatId || !liveBubble) return;
  const w = workOf(liveBubble);
  try {
    const data = await api(`/ai/chat/process?chatId=${encodeURIComponent(chatId)}`);
    renderProcess(w, (data && data.process) || {});
  } catch {
    /* 补不回来就当没有：状态行照样在走，不影响正文 */
  }
}

/** 历史里的那一轮：气泡里放一个可展开的过程区，点开才去后端拉明细。 */
function attachHistoryWork(textEl, chatId, count) {
  const w = workOf(textEl);
  if (!w) return;
  w.root.hidden = false;
  const n = Number(count) || 0;
  w.label.textContent = n ? `过程 · ${n} 次调用` : "过程";
  w.hasStatus = true;
  w.status.disabled = false;
  w.toggle.hidden = false;
  if (n) {
    w.summary.textContent = `已使用工具 ${n} 条`;
    w.summary.hidden = false;
  }
  let loaded = false;
  w.status.addEventListener("click", async () => {
    if (loaded) return;
    loaded = true;
    w.status.disabled = true;
    w.toggle.textContent = "加载中…";
    try {
      const data = await api(`/ai/chat/process?chatId=${encodeURIComponent(chatId)}`);
      renderProcess(w, (data && data.process) || {});
      if (!w.rows.length && w.think.hidden) {
        const li = toolRowNode("过程", "这一轮没有留下过程");
        li.dataset.state = "ok";
        w.tools.append(li);
      }
      w.detail.hidden = false;
      w.open = true;
      w.root.dataset.open = "true";
      w.toggle.hidden = false;
      w.toggle.textContent = "收起";
    } catch (err) {
      const li = toolRowNode("读取过程", err.message);
      li.dataset.state = "error";
      w.tools.append(li);
      w.detail.hidden = false;
    }
    scrollBottom();
  });
}

function fmtToolMs(ms) {
  if (typeof ms !== "number" || ms < 0) return "";
  return ms >= 1000 ? `${(ms / 1000).toFixed(1)}s` : `${Math.round(ms)}ms`;
}

/** 一开轮就把气泡落下来，过程区立刻能显示状态，不用等第一段正文。 */
function ensureLiveBubble(who) {
  if (liveBubble) return liveBubble;
  liveBubble = addMessage("assistant", "", null, who || null);
  return liveBubble;
}

function handleEvent(ev) {
  switch (ev.type) {
    case "start": {
      hideStatus();
      const b = ensureLiveBubble(null);
      workRunning(workOf(b), `已启动 ${ev.cli || ""}`.trim() || "已启动");
      scrollBottom();
      break;
    }
    case "status": {
      if (!ev.text) break;
      if (liveBubble) {
        // 后端每次都带 silentSec：切走再回来接着数，不会把计时从头来过。
        workRunning(workOf(liveBubble), ev.text, ev.silentSec);
        scrollBottom();
      } else {
        showStatus(ev.text, ev.silentSec);
      }
      break;
    }
    case "handoff": {
      hideStatus();
      liveBubble = null;
      const relay = document.createElement("div");
      relay.className = "relay" + (ev.ok === false ? " relay-off" : "");
      relay.textContent =
        ev.ok === false
          ? `↳ 没转给 ${ev.botName || "它"}：${ev.reason || "它正忙"}`
          : `↳ 交给 ${ev.botName || "它"} 接着看`;
      $("#messages").append(relay);
      if (ev.ok !== false) showStatus(`${ev.botName || "它"} 正在看…`);
      scrollBottom();
      break;
    }
    case "snapshot": {
      // 刷新/切回来：后端一次补上已生成的全部正文，按「谁说」还原成几条气泡，
      // 后面继续收增量，接在最后一段后面。这一步只负责画，不负责决定在不在跑。
      hideStatus();
      liveBubble = null;
      const segs = Array.isArray(ev.segments) && ev.segments.length
        ? ev.segments
        : ev.text
          ? [{ botId: "", text: ev.text }]
          : [];
      const groups = [];
      for (const seg of segs) {
        const bid = seg.botId || "";
        const last = groups[groups.length - 1];
        if (last && last.botId === bid) last.text += seg.text || "";
        else groups.push({ botId: bid, name: seg.botName || "", text: seg.text || "" });
      }
      for (let i = 0; i < groups.length; i += 1) {
        const g = groups[i];
        liveBubble = addMessage(
          "assistant",
          "",
          null,
          g.botId ? { id: g.botId, name: g.name || "Bot" } : null
        );
        if (g.botId) liveBubble.dataset.bot = g.botId;
        setMd(liveBubble, g.text);
        // 最后一段就是还在长的那条：过程区接着显示「在跑」，后面的 status 会接手。
        if (i === groups.length - 1 && runOf(convKey()).running) {
          const w = workOf(liveBubble);
          workRunning(w, PHASE_IDLE);
          workReasoning(w, ev.reasoning || "");
          seedWork(state.live && state.live.chatId);
        }
      }
      scrollBottom();
      break;
    }
    case "delta": {
      hideStatus();
      if (ev.botId) {
        // 接力过来的另一个 Bot：单独一条气泡，不接在上一个 Bot 的正文后面。
        if (!liveBubble || liveBubble.dataset.bot !== ev.botId) {
          liveBubble = addMessage("assistant", "", null, {
            id: ev.botId,
            name: ev.botName || "Bot",
          });
          liveBubble.dataset.bot = ev.botId;
        }
      } else if (!liveBubble || liveBubble.dataset.bot) {
        liveBubble = addMessage("assistant", "");
      }
      // 正文开始往下长：状态就地换成「正在写答复」，过程区不动，绝不在正文中间另起一条。
      const w = workOf(liveBubble);
      if (w.running) workRunning(w, "正在写答复");
      else if (!w.hasStatus) workRunning(w, "正在写答复");
      streamMd(liveBubble, ev.text || "");
      break;
    }
    case "reasoning": {
      if (!liveBubble) break;
      workReasoning(workOf(liveBubble), ev.text || "");
      break;
    }
    case "tool": {
      if (ev.botId && liveBubble && liveBubble.dataset.bot && liveBubble.dataset.bot !== ev.botId) {
        liveBubble = null; // 换了一个 Bot 调工具：另起一条，别混进上一条的过程
      }
      const b = ensureLiveBubble(
        ev.botId ? { id: ev.botId, name: ev.botName || "Bot" } : null
      );
      if (ev.botId && !b.dataset.bot) b.dataset.bot = ev.botId;
      workTool(workOf(b), ev);
      break;
    }
    case "error": {
      hideStatus();
      if (liveBubble) workFinish(workOf(liveBubble), null, true);
      const box = document.createElement("div");
      box.className = "err";
      box.textContent = ev.reason || "运行失败";
      $("#messages").append(box);
      scrollBottom();
      runOf(convKey()).running = false;
      break;
    }
    case "attachment": {
      // bot 这一轮产出的图：贴在正文下面，不再只剩一个本地路径换来的空行。
      const b = liveBubble || ensureLiveBubble(ev.botId ? { id: ev.botId, name: ev.botName || "Bot" } : null);
      appendTurnAttachments(b, ev.attachments || []);
      scrollBottom();
      break;
    }
    case "done": {
      hideStatus();
      if (liveBubble && !(liveBubble._raw || "").trim() && ev.text) {
        setMd(liveBubble, ev.text);
      }
      if (liveBubble) workFinish(workOf(liveBubble), ev.elapsedMs);
      liveBubble = null;
      runOf(convKey()).running = false;
      scrollBottom();
      break;
    }
    /* ---- 群聊：这一轮叫了谁、谁在说、谁被跳过 ---- */
    case "group": {
      hideStatus();
      liveBubble = null;
      const names = (ev.queue || []).map((m) => m.name).join("、");
      const line = document.createElement("div");
      line.className = "relay";
      line.textContent = names ? `↳ 这一轮由 ${names} 接` : "↳ 这一轮没人接";
      $("#messages").append(line);
      scrollBottom();
      break;
    }
    case "member": {
      hideStatus();
      liveBubble = null;
      showStatus(`${ev.botName || "它"} 正在说…`);
      break;
    }
    case "skip": {
      hideStatus();
      const line = document.createElement("div");
      line.className = "relay relay-off";
      line.textContent = `↳ 跳过 ${ev.botName || "它"}：${ev.reason || "它正忙"}`;
      $("#messages").append(line);
      scrollBottom();
      break;
    }
    case "end": {
      hideStatus();
      liveBubble = null;
      runOf(convKey()).running = false;
      break;
    }
    default:
      break;
  }
}

async function send() {
  if (state.currentGroupId) return sendGroup();
  const bot = currentBot();
  const input = $("#input");
  const text = input.value.trim();
  if (!bot) return;
  if (!bot.cliId) {
    $("#hint").textContent = "这个 Bot 还没绑 CLI，先去配置里选一个。";
    return;
  }
  if (!text && !pendingAtts.length) return;

  const key = `bot:${bot.id}`;
  const run = runOf(key);
  // 它还在回上一条：不顶掉它，把那一轮接回来看清再说。要发新话得先点中断。
  if (run.running || (state.live && state.live.key === key)) {
    $("#hint").textContent = "它还在回上一条，等它说完或点中断再发。";
    await syncRunning({ quiet: true });
    return;
  }

  const botId = bot.id;
  const empty = $("#messages").querySelector(".empty");
  if (empty) empty.remove();

  const atts = pendingAtts.slice();
  addMessage("user", text, atts);
  state.history.push({ role: "user", text, attachments: atts });
  liveBubble = null;
  input.value = "";
  closeAt();
  autoGrow();
  pendingAtts = [];
  renderAttachments();
  delete drafts[key];
  rememberDraft();
  state.busy = true;
  run.running = true;
  run.chatId = null;
  run.lastSeq = 0;
  run.reconnect = 0;
  setRunning(true);
  $("#hint").textContent = "";
  showStatus(`正在启动 ${bot.cliId}`);

  const ctrl = new AbortController();
  closeLive();
  state.live = { key, chatId: null, ctrl };
  let reply = "";
  let relayName = "";
  let relayReply = "";

  try {
    const res = await fetch("/ai/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json", ...authHeaders() },
      body: JSON.stringify({
        botId: botId,
        message: text,
        model: pickedModel(),
        effort: $("#selEffort").value || null,
        attachments: atts.map((a) => a.id),
      }),
      signal: ctrl.signal,
    });

    if (res.status === 409) {
      // 后端说它还开着一条：不是失败，是「先别顶掉它」。接回那一轮即可。
      const data = await res.json().catch(() => ({}));
      $("#hint").textContent = data.reason || "这个 Bot 还在跑上一条。";
      throw new Error(""); // 已给过提示，不再叠一条错误框
    }
    if (!res.ok) {
      const data = await res.json().catch(() => ({}));
      throw new Error(data.reason || data.code || `HTTP ${res.status}`);
    }
    state.busy = false; // 这一轮已经在后端立住了，后面的看护交给 syncRunning

    await readStream(res, (ev) => {
      // 切走了 / 换了一轮：旧流一律丢弃，一个字都不写进现在的视图。
      if (!state.live || state.live.ctrl !== ctrl) return;
      if (ev.seq) run.lastSeq = Math.max(run.lastSeq || 0, Number(ev.seq) || 0);
      if (ev.type === "start" && ev.chatId) {
        state.live.chatId = ev.chatId;
        run.chatId = ev.chatId;
      }
      if (ev.type === "delta") {
        // 带 botId 的是接力过来的另一个 Bot，不能混进当前 Bot 的正文。
        if (ev.botId) {
          relayName = ev.botName || relayName;
          relayReply += ev.text || "";
        } else {
          reply += ev.text || "";
        }
      }
      handleEvent(ev);
    });
    if (reply) state.history.push({ role: "assistant", text: reply });
    if (relayReply) state.history.push({ role: "assistant", author: relayName, text: relayReply });
    run.running = false;
    run.chatId = null;
  } catch (err) {
    const mine = state.live && state.live.ctrl === ctrl;
    if (err.message && mine) {
      const box = document.createElement("div");
      box.className = "err";
      box.textContent = err.message;
      $("#messages").append(box);
    }
    if (ctrl.abortedBySwitch) {
      // 只是切走了，不算结束：后端还在跑，回来再接。
    } else {
      run.running = false;
    }
  } finally {
    if (state.live && state.live.ctrl === ctrl) {
      state.live = null;
      hideStatus();
      liveBubble = null;
    }
    state.busy = false;
    if (!run.running) setRunning(false);
    renderBots();
    // 收尾后再问一次后端：连接断了但那一轮还活着的话，这里会把它接回来。
    if (!ctrl.abortedBySwitch) setTimeout(() => syncRunning({ quiet: true }), 400);
  }
}

/* 群聊：一轮 */
let groupAbort = null;

async function sendGroup() {
  const group = currentGroup();
  const input = $("#input");
  const text = input.value.trim();
  if (!group || !text) return;
  if (state.running) return;

  const gid = group.id;
  const empty = $("#messages").querySelector(".empty");
  if (empty) empty.remove();

  addMessage("user", text);
  state.history.push({ role: "user", text });
  liveBubble = null;
  input.value = "";
  closeAt();
  autoGrow();
  setRunning(true);
  $("#hint").textContent = "";
  showStatus("把话带到群里");

  const controller = new AbortController();
  groupAbort = controller;
  // 每个成员的回答单独攒一条历史：切换成员时把上一条落下来。
  let speaker = "";
  let said = "";
  const flush = () => {
    if (speaker && said.trim()) {
      state.history.push({ role: "assistant", author: speaker, text: said });
    }
    speaker = "";
    said = "";
  };

  try {
    const res = await fetch("/ai/groups/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json", ...authHeaders() },
      body: JSON.stringify({ groupId: gid, message: text }),
      signal: controller.signal,
    });
    if (!res.ok) {
      const data = await res.json().catch(() => ({}));
      throw new Error(data.reason || data.code || `HTTP ${res.status}`);
    }
    await readStream(res, (ev) => {
      if (state.currentGroupId !== gid) return;
      if (ev.type === "member") {
        flush();
        speaker = ev.botName || "";
      } else if (ev.type === "delta" && ev.botId) {
        said += ev.text || "";
      }
      handleEvent(ev);
    });
    flush();
  } catch (err) {
    if (err.name !== "AbortError" && state.currentGroupId === gid) {
      const box = document.createElement("div");
      box.className = "err";
      box.textContent = err.message;
      $("#messages").append(box);
    }
  } finally {
    if (state.currentGroupId === gid) {
      hideStatus();
      setRunning(false);
    }
    if (groupAbort === controller) groupAbort = null;
  }
}

/* 群聊正在跑时切回来：每个成员是各自一条流，没法从中间接回，
   所以只轮询到跑完，再把这轮完整记录拉一遍。 */
async function resumeGroupIfRunning() {
  const group = currentGroup();
  if (!group) return;
  const gid = group.id;
  try {
    const live = await api(`/ai/groups/live?groupId=${encodeURIComponent(gid)}`);
    if (state.currentGroupId !== gid || !live.running) return;
    setRunning(true);
    showStatus("这个群还在跑，等这一轮说完…");
    while (state.currentGroupId === gid) {
      await new Promise((r) => setTimeout(r, 2000));
      if (state.currentGroupId !== gid) return;
      const now = await api(`/ai/groups/live?groupId=${encodeURIComponent(gid)}`);
      if (!now.running) break;
    }
    if (state.currentGroupId !== gid) return;
    hideStatus();
    await loadGroupMessages();
  } catch {
    /* 接不上就当没在跑 */
  } finally {
    if (state.currentGroupId === gid) {
      hideStatus();
      setRunning(false);
    }
  }
}

/* ---------------- 对话右键菜单 ---------------- */

function historyToMarkdown() {
  const group = currentGroup();
  const bot = currentBot();
  const fallback = group ? group.name : bot?.name || "Bot";
  const lines = [group ? `# 群聊「${group.name}」的对话` : `# 和 ${fallback} 的对话`, ""];
  for (const row of state.history) {
    // 系统代发的开场不是对话内容，导出时跳过，别让「我」多出一句没说过的话。
    if (row.synthetic) continue;
    // 群里的每条回答标它的发言人；私聊里接力过来的也标名字。
    const who = row.role === "user" ? "我" : row.author || fallback;
    lines.push(`**${who}**`, "");
    lines.push(String(row.text || "").trim() || "（无正文）", "");
    for (const a of row.attachments || []) {
      lines.push(`- 附件：${a.name || a.id}`);
    }
    if ((row.attachments || []).length) lines.push("");
  }
  return lines.join("\n");
}

$("#messages").addEventListener("scroll", onMessagesScroll);

$("#jumpLatest").addEventListener("click", jumpToLatest);

$("#messages").addEventListener("contextmenu", (e) => {
  e.preventDefault();
  showPop($("#convMenu"), pointAnchor(e.clientX, e.clientY));
});

$("#convMenu").addEventListener("click", async (e) => {
  const item = e.target.closest(".pop-item");
  if (!item) return;
  hidePop();
  const act = item.dataset.act;
  const group = currentGroup();
  const bot = currentBot();
  if (!bot && !group) return;
  const who = group ? group.name : bot?.name || "Bot";

  if (act === "copy") {
    const md = historyToMarkdown();
    if (!state.history.length) {
      toast("还没有对话可复制");
      return;
    }
    try {
      await navigator.clipboard.writeText(md);
      toast("已复制全部对话");
    } catch {
      toast("复制失败，浏览器没给剪贴板权限");
    }
    return;
  }

  if (act === "export") {
    if (!state.history.length) {
      toast("还没有对话可导出");
      return;
    }
    const blob = new Blob([historyToMarkdown()], { type: "text/markdown;charset=utf-8" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = `${who}-对话.md`;
    document.body.append(a);
    a.click();
    setTimeout(() => {
      URL.revokeObjectURL(a.href);
      a.remove();
    }, 500);
    toast("已导出 Markdown");
    return;
  }

  if (act === "clear") {
    askConfirm(
      {
        title: "清空对话",
        text: `确定清空和「<b>${escapeHtml(who)}</b>」的全部对话记录吗？`,
        box: "记录删掉后不能恢复。",
        okLabel: "清空",
      },
      async () => {
        try {
          if (group) {
            await post("/ai/groups/clear", { groupId: group.id });
            await selectGroup(group.id);
          } else {
            await post("/ai/sessions/clear", { botId: bot.id });
            await selectBot(bot.id);
          }
          toast("对话已清空");
        } catch (err) {
          toast(`清空失败：${err.message}`);
        }
      }
    );
  }
});

/* ---------------- 配置弹窗 ---------------- */

function fillEditor(bot) {
  state.editingId = bot ? bot.id : null;
  $("#editorTitle").textContent = bot ? "配置 Bot" : "新建 Bot";
  const f = $("#editorForm").elements;
  f.namedItem("name").value = bot?.name || "";
  f.namedItem("task").value = bot?.task || "";
  f.namedItem("defaultModel").value = bot?.defaultModel || "";
  f.namedItem("level").value = bot?.level || "act";
  f.namedItem("enabled").checked = bot ? Boolean(bot.enabled) : true;
  $("#btnDelete").hidden = !bot;
  $("#editorNote").textContent = "";

  const cliSelect = $("#edCli");
  cliSelect.innerHTML = `<option value="">（不绑，先只存配置）</option>`;
  for (const cli of state.clis) {
    const opt = document.createElement("option");
    opt.value = cli.id;
    opt.textContent = cli.ok ? `${cli.name} ${cli.version}` : `${cli.name}（不可用）`;
    opt.disabled = !cli.ok;
    cliSelect.append(opt);
  }
  cliSelect.value = bot?.cliId || "";

  applyEditorOptions(bot?.cliId || "", bot?.defaultModel || "", bot?.defaultEffort || "");
  fillEditorCaps(bot ? bot.id : "");
}

function openEditor(bot, focusName) {
  fillEditor(bot);
  openDlg($("#editor"));
  setTimeout(() => {
    const name = $("#editorForm").elements.namedItem("name");
    name.focus();
    if (focusName && bot) name.select();
  }, 120);
}

async function applyEditorOptions(cliId, model, effort) {
  const datalist = $("#modelList");
  const effortSelect = $("#edEffort");
  datalist.innerHTML = "";
  fillEfforts(effortSelect, []);
  $("#editorNote").textContent = cliId ? "正在探测这个 CLI 的模型…" : "";
  if (!cliId) return;
  try {
    const data = await fetchOptions(cliId);
    for (const item of data.modelOptions || []) {
      const opt = document.createElement("option");
      opt.value = item.id;
      opt.label = modelOptionText(item);
      datalist.append(opt);
    }
    fillEfforts(effortSelect, effortsForModel(data, model));
    effortSelect.value = effort || "";
    const total = (data.modelOptions || []).length;
    $("#editorNote").textContent = total
      ? `探测到 ${total} 个模型（${data.source === "cli" ? "来自 CLI 实时清单" : "静态声明"}）`
      : "这个 CLI 的模型清单没探到，可以手填模型名";
  } catch (err) {
    $("#editorNote").textContent = `模型探测失败：${err.message}`;
  }
}

$("#edCli").addEventListener("change", (e) => {
  // 换 CLI：模型和强度都跟着这个 CLI 重探，已填的模型名不再适用
  applyEditorOptions(e.target.value || "", "", "");
});

$("#edModel").addEventListener("change", (e) => {
  const cliId = $("#edCli").value || "";
  const data = state.options[cliId];
  if (data) fillEfforts($("#edEffort"), effortsForModel(data, e.target.value || ""));
});

$("#btnNew").addEventListener("click", () => openEditor(null, false));
$("#btnCancel").addEventListener("click", () => closeDlg($("#editor")));

$("#editorForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = $("#editorForm").elements;
  const payload = {
    name: f.namedItem("name").value.trim(),
    task: f.namedItem("task").value.trim(),
    cliId: f.namedItem("cliId").value || null,
    level: f.namedItem("level").value,
    defaultModel: f.namedItem("defaultModel").value.trim(),
    defaultEffort: f.namedItem("defaultEffort").value,
    enabled: f.namedItem("enabled").checked,
  };
  if (state.editingId) payload.id = state.editingId;

  try {
    const data = await post("/ai/bots", payload);
    if (!data.ok) throw new Error(data.reason || "保存失败");
    await saveEditorCaps(data.bot.id);
    closeDlg($("#editor"));
    state.currentId = data.bot.id;
    await loadBots();
    await selectBot(data.bot.id);
    toast(`已保存「${data.bot.name}」`);
  } catch (err) {
    $("#editorNote").textContent = err.message;
  }
});

$("#btnDelete").addEventListener("click", () => {
  const bot = currentBot();
  if (!bot) return;
  const id = bot.id;
  const name = bot.name;
  closeDlg($("#editor"));
  state.menuBotId = id;
  setTimeout(() => {
    askConfirm(
      {
        title: "删除 Bot",
        text: `确定删除「<b>${escapeHtml(name)}</b>」吗？`,
        box: "它的家目录和对话记录会一起删掉，不能恢复。",
        okLabel: "删除",
      },
      async () => {
        try {
          const data = await post("/ai/bots/delete", { botId: id });
          if (!data.ok) throw new Error(data.reason || "删除失败");
          state.currentId = null;
          await loadBots();
          // 配置删了但家目录被占用删不掉：如实说一声，别让人以为清干净了。
          toast(data.homeError ? `「${name}」已删，家目录没删掉：${data.homeError}` : `已删除「${name}」`);
        } catch (err) {
          toast(`删除失败：${err.message}`);
        }
      }
    );
  }, 200);
});

/* ---------------- 输入区 ---------------- */

function syncSend() {
  const empty = !$("#input").value.trim() && !pendingAtts.length;
  $("#btnSend").classList.toggle("off", empty);
}

function autoGrow() {
  const input = $("#input");
  input.style.height = "auto";
  input.style.height = Math.min(input.scrollHeight, 150) + "px";
}

/* ---------------- @ 补全：输入 @ 弹出 Bot 列表 ---------------- */

const atPop = $("#atPop");
const atState = { open: false, items: [], index: 0, start: 0, end: 0 };

function atCandidates(query) {
  const group = currentGroup();
  const cur = currentBot();
  const q = String(query || "").toLowerCase();
  // 群聊里只列群成员（@ 非成员等于没 @，干脆不列）；私聊里排除自己。
  const pool = group
    ? state.bots.filter((b) => (group.members || []).includes(b.id))
    : state.bots.filter((b) => b.id !== cur?.id);
  return pool
    .filter((b) => b.enabled !== false && b.cliId && String(b.name || "").trim())
    .map((b) => {
      const name = String(b.name).toLowerCase();
      const rank = !q ? 0 : name.startsWith(q) ? 0 : name.includes(q) ? 1 : -1;
      return { bot: b, rank };
    })
    .filter((x) => x.rank >= 0)
    .sort((a, b) => a.rank - b.rank || String(a.bot.name).localeCompare(String(b.bot.name)))
    .slice(0, 6)
    .map((x) => x.bot);
}

function atQuery() {
  const el = $("#input");
  const pos = el.selectionStart ?? 0;
  // @ 前面必须是行首/空白/标点（"a@b" 这种不发），@ 到光标之间不许有空白
  const m = el.value.slice(0, pos).match(/(^|[\s\u00a0(（\[【,，、:：])@([^\s@]{0,20})$/);
  if (!m) return null;
  const query = m[2];
  return { query, start: pos - query.length - 1, end: pos };
}

function closeAt() {
  atState.open = false;
  atState.items = [];
  atState.index = 0;
  atPop.hidden = true;
  atPop.innerHTML = "";
}

function placeAtPop() {
  const r = $("#input").getBoundingClientRect();
  atPop.style.left = Math.round(r.left) + "px";
  atPop.style.bottom = Math.round(window.innerHeight - r.top + 8) + "px";
  atPop.style.width = Math.round(Math.max(200, Math.min(r.width, 320))) + "px";
}

function paintAt() {
  atPop.innerHTML = "";
  atState.items.forEach((bot, i) => {
    const row = document.createElement("div");
    row.className = "at-item" + (i === atState.index ? " on" : "");

    const av = document.createElement("span");
    av.className = "av " + botAvatarClass(bot);
    av.textContent = initial(bot.name);

    const name = document.createElement("span");
    name.className = "at-name";
    name.textContent = "@" + bot.name;

    const hint = document.createElement("span");
    hint.className = "at-hint";
    hint.textContent = bot.cliId || "";

    row.append(av, name, hint);
    row.addEventListener("mousedown", (e) => {
      e.preventDefault(); // 别让 textarea 失焦，否则选不中
      insertAt(bot);
    });
    atPop.append(row);
  });
  atPop.hidden = false;
  placeAtPop();
}

function refreshAt() {
  const q = atQuery();
  if (!q) return closeAt();
  const items = atCandidates(q.query);
  if (!items.length) return closeAt();
  atState.open = true;
  atState.items = items;
  atState.start = q.start;
  atState.end = q.end;
  atState.index = Math.min(atState.index, items.length - 1);
  paintAt();
}

function insertAt(bot) {
  const el = $("#input");
  const text = "@" + bot.name + " ";
  el.value = el.value.slice(0, atState.start) + text + el.value.slice(atState.end);
  const pos = atState.start + text.length;
  el.setSelectionRange(pos, pos);
  closeAt();
  el.focus();
  autoGrow();
  syncSend();
}

$("#input").addEventListener("input", refreshAt);
$("#input").addEventListener("compositionend", () => setTimeout(refreshAt, 0));
$("#input").addEventListener("blur", () => setTimeout(closeAt, 120));
window.addEventListener("resize", () => {
  if (atState.open) placeAtPop();
});
window.addEventListener("scroll", closeAt, true);

// 必须比下面那个「Enter 发送」的监听先跑，否则 Enter 会既选中又发送。
$("#input").addEventListener("keydown", (e) => {
  if (!atState.open) return;
  if (e.isComposing || e.keyCode === 229) return; // 输入法组词中，别抢键
  if (e.key === "ArrowDown" || e.key === "ArrowUp") {
    e.preventDefault();
    e.stopImmediatePropagation();
    const n = atState.items.length;
    atState.index = (atState.index + (e.key === "ArrowDown" ? 1 : -1) + n) % n;
    paintAt();
    return;
  }
  if (e.key === "Enter" || e.key === "Tab") {
    e.preventDefault();
    e.stopImmediatePropagation();
    insertAt(atState.items[atState.index]);
    return;
  }
  if (e.key === "Escape") {
    e.preventDefault();
    e.stopImmediatePropagation();
    closeAt();
  }
});

$("#input").addEventListener("input", () => {
  syncSend();
  autoGrow();
  rememberDraft();
});

$("#btnStop").addEventListener("click", async () => {
  const group = currentGroup();
  if (group) {
    try {
      await post("/ai/groups/abort", { groupId: group.id });
    } catch (err) {
      $("#hint").textContent = err.message;
    }
    return;
  }
  const bot = currentBot();
  if (!bot) return;
  const key = `bot:${bot.id}`;
  try {
    // 先掉读者再喊停：这样停下来的那一刻不会还挂着一条半死的流。
    closeLive();
    await post("/ai/chat/abort", { botId: bot.id });
    runOf(key).running = false;
    runOf(key).chatId = null;
    setRunning(false);
    renderBots();
    hideStatus();
    liveBubble = null;
    await loadHistory();
  } catch (err) {
    $("#hint").textContent = err.message;
  }
});

$("#composer").addEventListener("submit", (e) => {
  e.preventDefault();
  send();
});

$("#input").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey) {
    e.preventDefault();
    send();
  }
});

$("#btnRescan").addEventListener("click", () => loadClis(true));

/* ---------------- 生产小组 ---------------- */

/* 一个组 = 预设铺出来的一排成员。左侧一行组 + 折叠的子行；点组行直接进编导。 */

function crewMemberIds() {
  const set = new Set();
  for (const crew of state.crews) {
    for (const m of crew.members || []) set.add(m.botId);
  }
  return set;
}

function crewOfBot(botId) {
  return state.crews.find((c) => (c.members || []).some((m) => m.botId === botId)) || null;
}

function crewFolded(id) {
  try {
    return localStorage.getItem(`crew:${id}:folded`) === "1";
  } catch {
    return false;
  }
}

function setCrewFolded(id, folded) {
  try {
    localStorage.setItem(`crew:${id}:folded`, folded ? "1" : "0");
  } catch {
    /* 存不下就这一屏有效 */
  }
}

async function loadCrews() {
  try {
    const data = await api("/ai/crews");
    state.crews = data.crews || [];
  } catch {
    state.crews = [];
  }
  renderCrews();
}

function renderCrews() {
  const list = $("#crewList");
  if (!list) return;
  list.innerHTML = "";

  for (const crew of state.crews) {
    const folded = crewFolded(crew.id);
    const members = crew.members || [];
    const director = members[0] || null;
    const snapshot = crew.snapshot || {};

    const li = document.createElement("li");
    li.className = "bot";
    li.dataset.id = crew.id;
    li.title = `${crew.name} · ${snapshot.name || crew.presetId} v${crew.presetVersion}`;

    const av = document.createElement("span");
    av.className = "av crew-av";
    av.innerHTML =
      '<svg width="14" height="14" viewBox="0 0 14 14" fill="none">' +
      '<path d="M7 2.2l4.6 2.3L7 6.8 2.4 4.5 7 2.2z" stroke="currentColor" stroke-width="1.2" stroke-linejoin="round"/>' +
      '<path d="M2.4 7.4L7 9.7l4.6-2.3M2.4 10.3L7 12.6l4.6-2.3" stroke="currentColor" stroke-width="1.2" stroke-linejoin="round"/></svg>';

    const txt = document.createElement("span");
    txt.className = "bot-txt";
    const name = document.createElement("span");
    name.className = "bot-n";
    name.textContent = crew.name;
    const meta = document.createElement("span");
    meta.className = "bot-s";
    const parts = [`${members.length} 个工位`, snapshot.name || crew.presetId];
    if (crew.updateAvail) parts.push("预设可更新");
    if (members.some((m) => m.missing)) parts.push("有成员缺失");
    if ((crew.warnings || []).length) parts.push("缺通道");
    if (director && botRunning(director.botId)) parts.push("运行中");
    meta.textContent = parts.join(" · ");
    txt.append(name, meta);

    const fold = document.createElement("button");
    fold.className = "bot-fold" + (folded ? " folded" : "");
    fold.title = folded ? `展开 ${members.length} 个工位` : "收起工位";
    fold.innerHTML = `<svg width="9" height="9" viewBox="0 0 9 9" fill="none"><path d="M1.6 2.9L4.5 6l2.9-3.1" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
    fold.addEventListener("click", (e) => {
      e.stopPropagation();
      setCrewFolded(crew.id, !folded);
      renderCrews();
    });

    const more = document.createElement("button");
    more.className = "bot-more";
    more.title = "小组";
    more.innerHTML = `<svg width="14" height="14" viewBox="0 0 14 14" fill="currentColor"><circle cx="2.6" cy="7" r="1.15"/><circle cx="7" cy="7" r="1.15"/><circle cx="11.4" cy="7" r="1.15"/></svg>`;

    li.append(av, txt, fold, more);

    // 点组行 = 直接找编导开工（编导是第一个工位）
    li.addEventListener("click", (e) => {
      if (e.target.closest(".bot-more") || e.target.closest(".bot-fold")) return;
      if (director && !director.missing) selectBot(director.botId);
    });
    li.addEventListener("contextmenu", (e) => {
      e.preventDefault();
      state.menuCrewId = crew.id;
      showPop($("#crewMenu"), pointAnchor(e.clientX, e.clientY));
    });
    more.addEventListener("click", (e) => {
      e.stopPropagation();
      e.preventDefault();
      state.menuCrewId = crew.id;
      const same = openPop === $("#crewMenu") && Date.now() - popOpenAt > 240;
      if (same) {
        hidePop();
        return;
      }
      showPop($("#crewMenu"), more);
    });

    list.append(li);

    if (folded) continue;
    for (const member of members) {
      const kid = document.createElement("li");
      kid.className =
        "bot crew-kid" +
        (member.botId === state.currentId ? " active" : "") +
        (member.missing ? " off" : "");
      kid.dataset.id = member.botId;
      kid.title = member.missing ? `${member.short}：成员已不存在` : `${member.short} · ${member.name}`;

      const kav = document.createElement("span");
      kav.className = "av";
      kav.textContent = initial(member.short);

      const ktxt = document.createElement("span");
      ktxt.className = "bot-txt";
      const kn = document.createElement("span");
      kn.className = "bot-n";
      kn.textContent = member.short;
      const ks = document.createElement("span");
      ks.className = "bot-s";
      const conns = member.connectors || [];
      const connReady = conns.filter((c) => c.status === "ready").length;
      ks.textContent = member.missing
        ? "已删除"
        : [
            member.cliId || "未绑 CLI",
            member.level === "read" ? "只读" : "执行",
            (member.caps || []).length ? `能力 ${member.caps.join("/")}` : "",
            (member.missingCaps || []).length ? `缺 ${member.missingCaps.join("/")}` : "",
            conns.length ? `连接器 ${connReady}/${conns.length}` : "",
          ]
            .filter(Boolean)
            .join(" · ");
      if ((member.missingCaps || []).length || (member.missingConnectors || []).length) {
        ks.classList.add("warn");
      }
      ktxt.append(kn, ks);
      kid.append(kav, ktxt);
      // 工位也会有未读（后端按 bot 记账），红点得跟着行走到小组里面
      const kbadge = unreadBadge("bot", member.botId);
      if (kbadge) kid.append(kbadge);

      if (!member.missing) {
        kid.addEventListener("click", () => selectBot(member.botId));
      }
      list.append(kid);
    }
  }
  syncFoldDots();
}

/* 预设商店：跟能力商店同一套卡片结构，动作从「安装」换成「新建小组」 */

const crewState = { presets: [] };

async function openCrewStore() {
  openDlg($("#crewStore"));
  await loadCrewStore();
}

async function loadCrewStore() {
  const note = $("#crewStoreNote");
  note.textContent = "正在读取预设…";
  try {
    const data = await api("/ai/crews/catalog");
    crewState.presets = data.crews || [];
    note.textContent = data.error ? data.error : `共 ${crewState.presets.length} 个预设`;
    renderCrewStore();
  } catch (err) {
    note.textContent = `读取失败：${err.message}`;
  }
}

function renderCrewStore() {
  const box = $("#crewStoreList");
  if (!crewState.presets.length) {
    box.innerHTML = `<div class="empty"><span>还没有可用的预设。</span></div>`;
    return;
  }
  box.innerHTML = crewState.presets
    .map((row) => {
      const ver = `v${escapeHtml(row.version)}`;
      const flow = (row.flow || [])
        .map((step) => `<span>${escapeHtml(step)}</span>`)
        .join("<i>→</i>");
      const act = row.orphan
        ? `<span class="cap-ins">已下架</span>`
        : `<button type="button" class="btn tiny primary" data-act="new">新建小组</button>`;
      return `<div class="cap-store-row" data-id="${escapeHtml(row.id)}">
        <div class="cap-store-main">
          <div class="cap-store-title">${escapeHtml(row.name)}<em>${ver}</em></div>
          <p class="cap-store-sum">${escapeHtml(row.summary || "（没写简介）")}</p>
          <div class="crew-flow">${flow}</div>
        </div>
        <div class="cap-store-actions">${act}</div>
      </div>`;
    })
    .join("");
}

function defaultCrewName(preset) {
  const base = String(preset.name || "小组").replace(/小组$/, "");
  let n = 1;
  const taken = new Set(state.crews.map((c) => c.name));
  while (taken.has(`${base}组${n}`)) n += 1;
  return `${base}组${n}`;
}

function openCrewEditor(preset) {
  state.editingCrewPreset = preset;
  const form = $("#crewForm");
  $("#crewTitle").textContent = `新建 · ${preset.name}`;
  $("#crewNote").textContent = "";
  form.elements.name.value = defaultCrewName(preset);

  const slots = preset.slots || [];
  $("#crewFlowLabel").textContent = `工位（${slots.length} 个，由预设决定；只能改按哪只 CLI 跑）`;

  const box = $("#crewSlots");
  box.innerHTML = "";
  const usable = state.clis.filter((c) => c.ok);
  // 默认按「这机器上你最常用的那只 CLI」预选，普通用户点开就能直接建组开工
  const usage = {};
  for (const b of state.bots || []) {
    if (b.cliId) usage[b.cliId] = (usage[b.cliId] || 0) + 1;
  }
  const preferred =
    Object.entries(usage)
      .sort((a, b) => b[1] - a[1])
      .map(([id]) => id)
      .find((id) => usable.some((c) => c.id === id)) ||
    (usable[0] ? usable[0].id : "");
  if (!usable.length) {
    box.innerHTML = '<div class="member-s">没有可用 CLI：先去底部「CLI 管理」装一个。</div>';
  }
  for (const slot of slots) {
    const row = document.createElement("div");
    row.className = "crew-slot";
    row.dataset.key = slot.key;

    const n = document.createElement("span");
    n.className = "crew-slot-n";
    n.textContent = slot.short;

    const cli = document.createElement("select");
    cli.className = "crew-cli";
    cli.innerHTML =
      '<option value="">不绑 CLI</option>' +
      usable
        .map((c) => `<option value="${escapeHtml(c.id)}">${escapeHtml(c.id)}</option>`)
        .join("");
    if (!cli.value) cli.value = preferred;

    const model = document.createElement("input");
    model.className = "crew-model";
    model.placeholder = "模型（空 = 跟随 CLI）";
    model.value = slot.defaultModel || "";

    const lv = document.createElement("select");
    lv.className = "crew-level";
    lv.innerHTML = '<option value="act">执行</option><option value="read">只读</option>';
    lv.value = slot.level || "act";

    row.append(n, cli, model, lv);
    box.append(row);
  }
  openDlg($("#crewEditor"));
}

$("#btnNewCrew").addEventListener("click", () => openCrewStore());
$("#btnCrewCancel").addEventListener("click", () => closeDlg($("#crewEditor")));
$("#btnCrewBack").addEventListener("click", () => {
  closeDlg($("#crewEditor"));
  openCrewStore();
});

$("#crewStoreList").addEventListener("click", async (e) => {
  const btn = e.target.closest("button[data-act='new']");
  if (!btn) return;
  const rowEl = btn.closest(".cap-store-row");
  if (!rowEl) return;
  const row = crewState.presets.find((p) => p.id === rowEl.dataset.id);
  if (!row) return;
  // 清单行只有概览，工位表在预设包里：点开时现取（后端没装会顺手装）
  const label = btn.textContent;
  btn.disabled = true;
  btn.textContent = "正在取预设…";
  try {
    const data = await api(`/ai/crews/preset?id=${encodeURIComponent(row.id)}`);
    closeDlg($("#crewStore"));
    openCrewEditor(data.preset || row);
  } catch (err) {
    $("#crewStoreNote").textContent = err.message;
  } finally {
    btn.disabled = false;
    btn.textContent = label;
  }
});

$("#crewForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const preset = state.editingCrewPreset;
  if (!preset) return;
  const name = (e.target.elements.name.value || "").trim();
  if (!name) {
    $("#crewNote").textContent = "小组名必填";
    return;
  }
  // 成员不由前端决定：只上报每个工位按哪只 CLI / 哪个模型跑
  const overrides = {};
  for (const row of $$("#crewSlots .crew-slot")) {
    overrides[row.dataset.key] = {
      cliId: row.querySelector(".crew-cli").value || "",
      model: row.querySelector(".crew-model").value.trim(),
      level: row.querySelector(".crew-level").value,
    };
  }
  const note = $("#crewNote");
  note.textContent = "正在铺成员…";
  try {
    const data = await post("/ai/crews", { presetId: preset.id, name, overrides });
    closeDlg($("#crewEditor"));
    await loadCrews();
    await loadBots();
    await loadWorkers();
    const director = (data.crew?.members || [])[0];
    if (director && director.botId) await selectBot(director.botId);
    // 建完再提醒缺件，绝不拦建组：给一条直达「连接」tab 的出路。
    const warns = data.crew?.warnings || [];
    if (warns.length) {
      toast(warns[0], {
        label: "去连接",
        fn: () => {
          connState.tab = "conn";
          openCapStore();
        },
      });
    } else {
      toast(`「${name}」已建好，${(data.crew?.members || []).length} 个工位就位`);
    }
  } catch (err) {
    note.textContent = err.message;
  }
});

$("#crewMenu").addEventListener("click", (e) => {
  const item = e.target.closest(".pop-item");
  if (!item) return;
  hidePop();
  const crew = state.crews.find((c) => c.id === state.menuCrewId);
  if (!crew) return;

  if (item.dataset.act === "open") {
    const director = (crew.members || [])[0];
    if (director && !director.missing) selectBot(director.botId);
    else toast("这个组的编导已经不在了");
    return;
  }
  if (item.dataset.act === "del") {
    askConfirm(
      {
        title: "整组删除",
        text: `确定删除「<b>${escapeHtml(crew.name)}</b>」整组吗？`,
        box: `${(crew.members || []).length} 个成员的配置、家目录和对话记录会一起删掉。预设本身留着，随时能再建。`,
        okLabel: "整组删除",
      },
      async () => {
        try {
          const data = await post("/ai/crews/delete", { crewId: crew.id });
          if (!data.ok) throw new Error(data.reason || "删除失败");
          if (crewOfBot(state.currentId)) state.currentId = null;
          await loadCrews();
          await loadBots();
          const warn = (data.problems || []).length
            ? `，${data.problems.length} 项没删干净：${data.problems[0]}`
            : "";
          toast(`已删除「${crew.name}」（${data.removed} 个成员）${warn}`);
        } catch (err) {
          toast(`删除失败：${err.message}`);
        }
      }
    );
  }
});

/* ---------------- 能力商店 ---------------- */

const capState = { busy: "", storeRows: [] };



async function openCapStore() {
  openDlg($("#capStore"));
  setCapTab(connState.tab);
  if (connState.tab === "caps") await loadStore();
}

async function loadStore() {
  const note = $("#capStoreNote");
  note.textContent = "正在读取清单…";
  try {
    const data = await api("/capabilities/catalog");
    capState.storeRows = data.capabilities || [];
    const where = data.error ? data.error : `共 ${capState.storeRows.length} 个能力`;
    note.textContent = where;
    renderStore();
  } catch (err) {
    note.textContent = `读取失败：${err.message}`;
  }
}

function renderStore() {
  const box = $("#capStoreList");
  if (!capState.storeRows.length) {
    box.innerHTML = `<div class="empty"><span>商店里暂时没有可装的能力。</span></div>`;
    return;
  }
  box.innerHTML = capState.storeRows
    .map((row) => {
      const ver = `v${escapeHtml(row.version)}`;
      let action;
      if (!row.installed) {
        action = `<button type="button" class="btn tiny primary" data-act="install">安装</button>`;
      } else if (row.orphan) {
        action = `<span class="cap-ins">已下架</span>
          <button type="button" class="btn tiny ghost" data-act="remove">卸载</button>`;
      } else if (row.update) {
        action = `<button type="button" class="btn tiny primary" data-act="install">更新到 ${ver}</button>
          <button type="button" class="btn tiny ghost" data-act="remove">卸载</button>`;
      } else {
        action = `<span class="cap-ins">已装 ${escapeHtml(row.installedVersion || row.version)}</span>
          <button type="button" class="btn tiny ghost" data-act="remove">卸载</button>`;
      }
      return `<div class="cap-store-row" data-id="${escapeHtml(row.id)}">
        <div class="cap-store-main">
          <div class="cap-store-title">${escapeHtml(row.name)}<em>${ver}</em></div>
          <p class="cap-store-sum">${escapeHtml(row.summary || "（没写简介）")}</p>
        </div>
        <div class="cap-store-actions">${action}</div>
      </div>`;
    })
    .join("");
}

async function storeAction(id, act) {
  const row = capState.storeRows.find((r) => r.id === id);
  if (!row || capState.busy) return;
  const note = $("#capStoreNote");
  capState.busy = id;
  note.textContent = act === "install" ? `正在安装「${row.name}」…` : `正在卸载「${row.name}」…`;
  try {
    if (act === "install") {
      await post("/capabilities/install", { id });
    } else {
      await post("/capabilities/uninstall", { id });
    }
    await loadStore();
    note.textContent =
      act === "install"
        ? `「${row.name}」已${row.installed ? "更新" : "安装"}到 v${row.version}`
        : `「${row.name}」已卸载`;
  } catch (err) {
    note.textContent = `${act === "install" ? "安装" : "卸载"}失败：${err.message}`;
  } finally {
    capState.busy = "";
  }
}

$("#capStoreList").addEventListener("click", async (e) => {
  const btn = e.target.closest("button[data-act]");
  if (!btn) return;
  const row = btn.closest(".cap-store-row");
  if (!row) return;
  const act = btn.dataset.act;
  if (act === "remove") {
    const item = capState.storeRows.find((r) => r.id === row.dataset.id);
    askConfirm(
      {
        title: "卸载能力",
        text: `确定卸载「<b>${escapeHtml(item?.name || row.dataset.id)}</b>」吗？`,
        box: "装在本机的这份会被删掉，所有 Bot 的勾选同时失效。",
        okLabel: "卸载",
      },
      () => storeAction(row.dataset.id, "remove"),
    );
    return;
  }
  await storeAction(row.dataset.id, act);
});

$("#btnCaps").addEventListener("click", () => openCapStore());

/* ---------------- 能力商店 · 连接 tab ---------------- */

// 「技能 = 怎么做，连接 = 连哪里」。同一个弹窗两个 tab，不另开入口。
// 连接器只做连接：凭证、登录态都在第三方 CLI / 官方 MCP 那边，这里只显示「通了没」。
// 界面上只有一个按钮「连接」：装程序、开登录页、等授权全在这一下里走完。
const CONN_STATUS = {
  ready: ["已连接", "on"],
  connecting: ["连接中", "busy"],
};

const connState = {
  rows: [],
  busy: "",
  progress: {},
  openedUrl: "",
  loaded: false,
  tab: (() => {
    try {
      const saved = localStorage.getItem("capTab");
      return saved === "conn" || saved === "lark" ? saved : "caps";
    } catch (_) {
      return "caps";
    }
  })(),
};

function setCapTab(tab) {
  const want = tab === "conn" ? "conn" : tab === "lark" ? "lark" : "caps";
  connState.tab = want;
  try {
    localStorage.setItem("capTab", want);
  } catch (_) {
    /* 本地存储不可用就只在本次会话里记 */
  }
  $$("#capTabs .m-tab").forEach((b) => b.classList.toggle("on", b.dataset.tab === want));
  $("#capPaneCaps").hidden = want !== "caps";
  $("#capPaneConn").hidden = want !== "conn";
  $("#capPaneLark").hidden = want !== "lark";
  if (want === "conn" && !connState.loaded) loadConns();
  if (want === "lark") loadLark();
}

function connBadge(status) {
  const [text, tone] = CONN_STATUS[status] || ["未连接", "off"];
  const spin = status === "connecting" ? `<i class="conn-spin"></i>` : "";
  return `<span class="conn-badge ${tone}">${spin}${escapeHtml(text)}</span>`;
}

async function loadConns() {
  const note = $("#connNote");
  note.textContent = "正在读取连接器…";
  try {
    const data = await api("/ai/connectors");
    connState.rows = data.connectors || [];
    connState.loaded = true;
    note.textContent = data.error ? data.error : "";
    renderConns();
  } catch (err) {
    note.textContent = `读取失败：${err.message}`;
  }
}

function connLine(row) {
  const p = connState.progress[row.id] || {};
  const stage = String(p.stage || "");
  if (row.status === "ready") return "";
  if (stage === "pack") return "正在装这个连接器…";
  if (stage === "install") {
    const cmd = (row.runtime || {}).cmd || "";
    return `正在装它自己的程序${cmd ? `（${cmd}）` : ""}，可能要一两分钟…`;
  }
  if (stage === "setup") {
    if (p.qr) return `二维码在 ${p.qr}，扫一下就好`;
    if (p.url) return "等你在浏览器里完成它的应用初始化…";
    return "正在初始化它的应用配置…";
  }
  if (stage === "login") {
    if (p.qr) return `二维码在 ${p.qr}，扫一下就好`;
    if (p.url) return "等你在浏览器里确认…";
    return "等你在它弹出的窗口里确认…";
  }
  if (stage === "need_key") return "填一下它的 Key 就能用";
  if (stage === "need_program") return p.error || "这条没给安装命令，得在它自己的页面装一次";
  if (stage === "manual") return "它的登录在它自己的客户端里，登完再点一次「连接」";
  if (stage === "need_again") return p.error || "再点一次「连接」就能继续";
  if (stage === "failed" || stage === "cancelled") return p.error || "没连上，再点一次「连接」";
  if (row.status === "connecting") return "连接中…";
  return "";
}

function connActions(row) {
  if (row.status === "ready") {
    return `<button type="button" class="btn tiny ghost" data-act="remove">断开</button>`;
  }
  if (row.status === "connecting") {
    return `<button type="button" class="btn tiny ghost" data-act="cancel">取消</button>`;
  }
  if (row.authType === "key") {
    return `${connInputs(row.authFields)}<button type="button" class="btn tiny primary" data-act="auth-save">连接</button>`;
  }
  return `<button type="button" class="btn tiny primary" data-act="connect">连接</button>`;
}

function renderConns() {
  const box = $("#connList");
  if (!connState.rows.length) {
    box.innerHTML = `<div class="empty"><span>清单里暂时没有可连接的通道。清单读不到时会退到程序自带的那份。</span></div>`;
    return;
  }
  box.innerHTML = connState.rows
    .map((row) => {
      const line = connLine(row);
      return `<div class="cap-store-row conn-row" data-id="${escapeHtml(row.id)}">
        <div class="cap-store-main">
          <div class="cap-store-title">${escapeHtml(row.name)}${connBadge(row.status)}</div>
          ${line ? `<p class="conn-line">${escapeHtml(line)}</p>` : ""}
        </div>
        <div class="cap-store-actions">${connActions(row)}</div>
      </div>`;
    })
    .join("");
}

function connInputs(fields) {
  if (!fields.length) return "";
  return fields
    .map(
      (f) => `<label class="conn-field"><span>${escapeHtml(f.label || f.key)}</span>
      <input type="password" data-field="${escapeHtml(f.key)}" autocomplete="off" placeholder="只存进本机凭证库" /></label>`,
    )
    .join("");
}

/* 连接中：每 2 秒问一次后端进度（装程序 → 登录），到位就自己变已连接。 */
let connPollTimer = 0;

function connPollStop() {
  if (connPollTimer) {
    clearInterval(connPollTimer);
    connPollTimer = 0;
  }
}

function connPollStart(id) {
  connPollStop();
  connPollTimer = setInterval(async () => {
    let res = {};
    try {
      res = await api(`/ai/connectors/connect/poll?id=${encodeURIComponent(id)}`);
    } catch (_) {
      return; // 后端一时没应答就下一轮再看，别打断人扫码
    }
    const stage = String(res.stage || "");
    connState.progress[id] = {
      stage,
      error: String(res.error || ""),
      url: String(res.url || ""),
      qr: String(res.qr || ""),
    };
    if (res.url && connState.openedUrl !== res.url) {
      connState.openedUrl = res.url;
      window.open(res.url, "_blank", "noopener");
      toast(stage === "setup" ? "初始化页已打开" : "登录页已打开");
    }
    renderConns();
    if (stage === "ready" || res.status === "ready") {
      connPollStop();
      const row = connState.rows.find((r) => r.id === id);
      $("#connNote").textContent = `「${row?.name || id}」已连接`;
      await loadConns();
      toast(`已连接「${row?.name || id}」`);
      return;
    }
    if (["failed", "need_program", "manual", "cancelled", "need_again"].includes(stage)) {
      connPollStop();
      await loadConns();
      const row = connState.rows.find((r) => r.id === id);
      const why = String(res.error || "");
      $("#connNote").textContent = why || `「${row?.name || id}」还没连上：再点一次「连接」`;
      if (why) toast(why);
    }
  }, 2000);
}

async function connAction(id, act, extra = {}) {
  if (connState.busy) return;
  const row = connState.rows.find((r) => r.id === id);
  if (!row) return;
  const note = $("#connNote");
  connState.busy = id;
  try {
    if (act === "connect") {
      connState.openedUrl = "";
      connState.progress[id] = { stage: "pack" };
      renderConns();
      note.textContent = `正在连接「${row.name}」…`;
      const started = await post("/ai/connectors/connect", { id });
      if (started.ok === false) throw new Error(started.reason || "起不了连接流程");
      connPollStart(id);
    } else if (act === "auth-save") {
      const res = await post("/ai/connectors/auth", { id, fields: extra.fields || {} });
      if (res.ok === false) throw new Error(res.error?.message || "Key 没存上");
      await loadConns();
      connState.progress[id] = {};
      note.textContent = `「${row.name}」Key 已存本机`;
      toast(`已连接「${row.name}」`);
    } else if (act === "cancel") {
      connPollStop();
      connState.progress[id] = { stage: "cancelled" };
      await post("/ai/connectors/connect/cancel", { id });
      await loadConns();
      toast(`已取消「${row.name}」`);
    } else if (act === "remove") {
      connPollStop();
      connState.progress[id] = {};
      await post("/ai/connectors/remove", { id });
      await loadConns();
      toast(`已断开「${row.name}」`);
    }
  } catch (err) {
    note.textContent = `操作失败：${err.message}`;
    toast(`操作失败：${err.message}`);
  } finally {
    connState.busy = "";
  }
}

$("#capTabs").addEventListener("click", (e) => {
  const btn = e.target.closest(".m-tab");
  if (!btn) return;
  setCapTab(btn.dataset.tab);
});

$("#connList").addEventListener("click", async (e) => {
  const btn = e.target.closest("button[data-act]");
  if (!btn) return;
  const act = btn.dataset.act;
  const row = btn.closest(".cap-store-row");
  const id = row?.dataset.id;
  if (!id) return;
  if (act === "remove") {
    const item = connState.rows.find((r) => r.id === id);
    askConfirm(
      {
        title: "断开这条连接",
        text: `确定断开「<b>${escapeHtml(item?.name || id)}</b>」吗？`,
        box: "本机这边存的包、Key 和记录都会删掉；第三方 CLI 自己的登录态不受影响、也不会被退登。用到它的工位会立刻缺这一棒。",
        okLabel: "断开",
      },
      () => connAction(id, "remove"),
    );
    return;
  }
  if (act === "auth-save") {
    const fields = {};
    $$("#connList input[data-field]").forEach((el) => {
      if (el.value.trim()) fields[el.dataset.field] = el.value.trim();
    });
    await connAction(id, "auth-save", { fields });
    return;
  }
  await connAction(id, act);
});

/* ---------------- 飞书内置通道 ----------------
   产品上只给人两步：点「连接飞书」扫码，手机上点一下选 Bot。
   界面上不出现"绑定表"这种概念，默认 Bot 就是唯一要设的东西；
   按会话单独指定收在「高级」里，平时没人会展开它。 */

const larkState = { busy: false, timer: 0, status: null };

function larkUsable() {
  return (state.bots || []).filter((b) => b.id && b.cliId && b.enabled !== false);
}

function larkSetBadge(text, tone) {
  const el = $("#larkBadge");
  if (!el) return;
  el.textContent = text;
  el.className = `conn-badge ${tone}`;
}

async function loadLark() {
  if (!$("#larkBadge")) return;
  try {
    const st = await api("/ai/lark/status");
    larkState.status = st;
    renderLark(st);
  } catch (err) {
    $("#larkHint").textContent = `读取失败：${err.message}`;
  }
}

function renderLark(st) {
  const on = !!st.enabled && !!st.running;
  larkSetBadge(on ? "已连接" : "未连接", on ? "on" : "off");
  const btn = $("#larkToggle");
  btn.textContent = on ? "断开" : "连接飞书";
  btn.classList.toggle("primary", !on);

  const usable = larkUsable();
  const want = String(st.defaultBotId || "");
  $("#larkDefault").innerHTML = [`<option value="">还没选</option>`]
    .concat(
      usable.map(
        (b) =>
          `<option value="${escapeHtml(b.id)}"${b.id === want ? " selected" : ""}>${escapeHtml(
            b.name || b.id,
          )} · ${escapeHtml(b.cliId || "")}</option>`,
      ),
    )
    .join("");
  $("#larkDefault").disabled = !on || !usable.length;

  const login = st.login || {};
  const hint = $("#larkHint");
  if (!st.hasCli) {
    hint.textContent = "这台电脑上没找到可用的飞书 lark-cli：先到「连接」里把飞书连接器连上。";
  } else if (!on) {
    hint.textContent = "扫一次码，之后在飞书单聊里直接说话。";
  } else if (login.state === "waiting") {
    hint.textContent = "等你在手机上扫码…";
  } else if (!st.onboarded) {
    hint.textContent = "已连上，但还没把选 Bot 的卡片发到你手机：点一下「断开」再「连接飞书」。";
  } else {
    hint.textContent = "已连上：在飞书里直接给这个机器人说话就行。";
  }

  $("#larkLast").textContent = st.lastEventAt
    ? `最近一条：${st.lastEventAt} · ${st.lastEventText || ""}`
    : "还没有消息进来。";

  const binds = Object.entries(st.bindings || {});
  $("#larkBindCount").textContent = String(binds.length);
  $("#larkBinds").innerHTML = binds.length
    ? `<div class="lark-adv-body">${binds
        .map(([chat, bot]) => {
          const row = (state.bots || []).find((b) => b.id === bot);
          return `<div class="lark-bind-row"><code>${escapeHtml(
            String(chat).slice(0, 12),
          )}…</code><span>${escapeHtml(row?.name || bot)}</span><span class="spacer"></span>
          <button type="button" class="tiny-btn" data-lark-unbind="${escapeHtml(chat)}">解除</button></div>`;
        })
        .join("")}</div>`
    : `<p class="conn-line">还没有单独指定的会话，全都走默认 Bot。</p>`;
}

function larkPollStop() {
  if (larkState.timer) {
    clearInterval(larkState.timer);
    larkState.timer = 0;
  }
}

function larkPollStart() {
  larkPollStop();
  larkState.timer = setInterval(async () => {
    let res = {};
    try {
      res = await api("/ai/lark/login/status");
    } catch (_) {
      return; // 后端一时没应答就下一轮再看，别打断人扫码
    }
    if (res.state === "authorized") {
      larkPollStop();
      $("#larkQrBox").hidden = true;
      $("#larkHint").textContent = "已授权：选 Bot 的卡片已经发到你手机上了。";
      toast("飞书已连上，手机里会收到卡片");
      await loadLark();
      return;
    }
    if (res.state === "error") {
      larkPollStop();
      $("#larkQrBox").hidden = true;
      $("#larkHint").textContent = res.message || "扫码没完成，再点一次「连接飞书」。";
      await loadLark();
    }
  }, 2000);
}

async function larkConnect() {
  if (larkState.busy) return;
  larkState.busy = true;
  try {
    $("#larkHint").textContent = "正在向飞书要授权码…";
    const res = await post("/ai/lark/login/start", {});
    if (res.ok === false) throw new Error(res.reason || "要不到授权码");
    $("#larkQr").src = res.qr || "";
    $("#larkQrBox").hidden = !res.qr;
    $("#larkHint").textContent = "用手机飞书扫上面的码（10 分钟内有效）。";
    larkPollStart();
  } catch (err) {
    $("#larkHint").textContent = `连不上：${err.message}`;
    toast(`连不上：${err.message}`);
  } finally {
    larkState.busy = false;
  }
}

$("#larkToggle").addEventListener("click", async () => {
  const on = !!larkState.status?.enabled;
  try {
    if (on) {
      await post("/ai/lark/off", {});
      larkPollStop();
      $("#larkQrBox").hidden = true;
      toast("已断开飞书");
      await loadLark();
    } else {
      await larkConnect();
    }
  } catch (err) {
    toast(`操作失败：${err.message}`);
  }
});

$("#larkDefault").addEventListener("change", async (e) => {
  try {
    await post("/ai/lark/default", { botId: e.target.value });
    toast("默认 Bot 已更新");
    await loadLark();
  } catch (err) {
    toast(`保存失败：${err.message}`);
  }
});

$("#larkBinds").addEventListener("click", async (e) => {
  const btn = e.target.closest("button[data-lark-unbind]");
  if (!btn) return;
  try {
    await post("/ai/lark/unbind", { chatId: btn.dataset.larkUnbind });
    await loadLark();
  } catch (err) {
    toast(`解除失败：${err.message}`);
  }
});

/* ---------------- Bot 编辑里的能力多选 ---------------- */

async function fillEditorCaps(botId) {
  const box = $("#edCaps");
  box.innerHTML = `<span class="cap-hint">读取已安装能力…</span>`;
  try {
    const inst = (await api("/capabilities")).capabilities || [];
    state.capInstalled = inst.map((c) => c.id);
    const mine = botId
      ? ((await api(`/bots/${encodeURIComponent(botId)}/capabilities`)).capabilities || [])
      : [];
    const on = new Set(mine.filter((c) => c.enabled).map((c) => c.id));
    if (!inst.length) {
      box.innerHTML = `<span class="cap-hint">还没装任何能力。保存后点左下角「能力商店」装一个，再回来勾。</span>`;
      return;
    }
    box.innerHTML = inst
      .map(
        (c) => `<label class="cap-choice"><input type="checkbox" value="${escapeHtml(c.id)}"${on.has(c.id) ? " checked" : ""} />
          <span>${escapeHtml(c.name)}</span><em>v${escapeHtml(c.version)}</em></label>`,
      )
      .join("");
  } catch (err) {
    box.innerHTML = `<span class="cap-hint">读不到能力列表：${escapeHtml(err.message)}</span>`;
  }
}

async function saveEditorCaps(botId) {
  const boxes = $$("#edCaps input[type=checkbox]");
  if (!boxes.length) return;
  const on = new Set(boxes.filter((b) => b.checked).map((b) => b.value));
  for (const cid of state.capInstalled || []) {
    try {
      await post(`/bots/${encodeURIComponent(botId)}/capabilities/${encodeURIComponent(cid)}`, {
        enabled: on.has(cid),
      });
    } catch (err) {
      /* 单个能力失败不拦保存 */
    }
  }
}

/* ---------------- CLI 管理 ---------------- */

function renderCliPanel() {
  const rows = $("#cliRows");
  rows.innerHTML = "";
  const installed = state.clis.filter((c) => c.ok);
  const broken = state.clis.filter((c) => !c.ok);

  for (const cli of installed) {
    const row = document.createElement("div");
    row.className = "cli-row";
    row.innerHTML = `<div class="cli-row-main">
        <div class="cli-row-name">${escapeHtml(cli.name)}</div>
        <div class="cli-row-path" title="${escapeHtml(cli.path)}">${escapeHtml(cli.path)}</div>
      </div>`;
    const pill = document.createElement("span");
    pill.className = "chip-tag";
    pill.textContent = cli.version || "未知版本";
    row.append(pill);
    rows.append(row);
  }

  for (const cli of broken) {
    const row = document.createElement("div");
    row.className = "cli-row";
    row.innerHTML = `<div class="cli-row-main">
        <div class="cli-row-name">${escapeHtml(cli.name)}</div>
        <div class="cli-row-path">装了但用不了：${escapeHtml(cli.reason || "未知原因")}</div>
      </div>`;
    const fix = document.createElement("button");
    fix.className = "btn tiny";
    fix.textContent = "重装";
    fix.addEventListener("click", () => startInstall(cli.id, ""));
    row.append(fix);
    rows.append(row);
  }

  for (const miss of state.missing) {
    const row = document.createElement("div");
    row.className = "cli-row missing";
    const main = document.createElement("div");
    main.className = "cli-row-main";
    main.innerHTML = `<div class="cli-row-name">${escapeHtml(miss.name)}</div>
      <div class="cli-row-path">未检测到${miss.bin && miss.bin.length ? "（可执行名 " + escapeHtml(miss.bin.join(" / ")) + "）" : ""}</div>`;

    const actions = document.createElement("div");
    actions.className = "cli-row-actions";
    let method = (miss.methods[0] || {}).id || "";
    if (miss.methods.length > 1) {
      const sel = document.createElement("select");
      sel.className = "cli-method";
      for (const m of miss.methods) {
        const opt = document.createElement("option");
        opt.value = m.id;
        opt.textContent = m.label;
        sel.append(opt);
      }
      sel.addEventListener("change", () => {
        method = sel.value;
      });
      actions.append(sel);
    }
    const btn = document.createElement("button");
    btn.className = "btn tiny primary";
    const busy = !!miss.installing || !!state.installing;
    btn.textContent = busy ? "安装中…" : "一键安装";
    btn.disabled = busy;
    btn.addEventListener("click", () => startInstall(miss.id, method));
    actions.append(btn);

    row.append(main, actions);
    rows.append(row);
  }

  const npmHint = state.hasNpm ? "" : " 本机没有 npm，npm 类安装会失败，先装 Node.js。";
  $("#cliPanelNote").textContent =
    `已装 ${installed.length} 个` +
    (state.missing.length ? `，可一键装 ${state.missing.length} 个。` : "，没有待安装项。") +
    npmHint;
}

async function startInstall(cliId, method) {
  if (state.installing) return;
  const log = $("#installLog");
  const body = $("#installLogBody");
  log.hidden = false;
  body.textContent = `准备安装 ${cliId}…`;
  $("#installLogTitle").textContent = `${cliId} · 准备中`;
  try {
    const job = await post(`/ai/cli/${encodeURIComponent(cliId)}/install`, { method });
    state.installing = job.id;
    renderCliPanel();
    await pollInstall(job);
  } catch (err) {
    body.textContent = `安装起不来：${err.message}`;
    $("#installLogTitle").textContent = `${cliId} · 失败`;
  } finally {
    state.installing = null;
    renderCliPanel();
  }
}

async function pollInstall(job) {
  const body = $("#installLogBody");
  const title = $("#installLogTitle");
  let lastCount = 0;
  for (;;) {
    let cur = job;
    try {
      cur = await api(`/ai/cli/install/${job.id}?tail=400`);
    } catch (err) {
      title.textContent = `${job.cliId} · 读取进度失败`;
      body.textContent += `\n[错误] ${err.message}`;
      return;
    }
    if (cur.lineCount !== lastCount) {
      body.textContent = cur.lines.join("\n");
      body.scrollTop = body.scrollHeight;
      lastCount = cur.lineCount;
    }
    title.textContent =
      `${job.cliId} · ` +
      (cur.state === "running" ? "安装中" : cur.state === "ok" ? "安装成功" : "安装失败");
    if (cur.state !== "running") {
      if (cur.state === "ok") {
        // 装完立刻重扫：新 CLI 会出现在左侧计数和 Bot 配置的下拉里。
        // 稍等一下——npm 刚写完的 .cmd 有时还被文件系统占着，扫早了会漏。
        await new Promise((r) => setTimeout(r, 1200));
        await loadClis(true);
      } else if (cur.error) {
        body.textContent += `\n\n[错误] ${cur.error}`;
      }
      return cur;
    }
    await new Promise((r) => setTimeout(r, 900));
  }
}

$("#btnCliPanel").addEventListener("click", async () => {
  openDlg($("#cliPanel"));
  renderCliPanel();
  await loadClis();
  renderCliPanel();
});
$("#btnCliPanelClose").addEventListener("click", () => closeDlg($("#cliPanel")));
$("#btnCliRescan").addEventListener("click", async () => {
  $("#cliPanelNote").textContent = "正在重新检测…";
  await loadClis(true);
  renderCliPanel();
});
$("#btnInstallHide").addEventListener("click", () => {
  $("#installLog").hidden = true;
});

/* 后台面：不和对话流抢，4 秒一拍。两件事——谁在跑（后端为准）、谁派了 worker。 */
function watchBackground() {
  const tick = () => {
    if (document.hidden) return;
    loadWorkers();
    syncRunningBots();
  };
  setInterval(tick, 4000);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) tick();
  });
}

/* 只更新「在跑」这一列，不动当前会话：侧栏的运行态不该靠本地猜。 */
async function syncRunningBots() {
  try {
    const data = await api("/ai/bots");
    const next = new Set(data.running || []);
    const changed =
      next.size !== state.runningBots.size || [...next].some((id) => !state.runningBots.has(id));
    state.runningBots = next;
    if (changed) renderBots();
  } catch {
    /* 后端刚起：下一拍再说 */
  }
}

/* ---------------- 侧栏区块折叠 ---------------- */
// 三个区块（Bots / 小组 / 群聊）各自可折，状态记在 localStorage：收起来的那几类
// 下次打开还是收着的。标题行整行可点，只有 + 不算（那是新建）。

const SIDE_FOLD_KEY = "multibot.side.folds";

function sideFoldMap() {
  try {
    const raw = JSON.parse(localStorage.getItem(SIDE_FOLD_KEY) || "{}");
    return raw && typeof raw === "object" ? raw : {};
  } catch {
    return {};
  }
}

function setSideFold(key, folded) {
  const label = document.querySelector(`.side-label[data-fold="${key}"]`);
  const body = document.querySelector(`[data-fold-body="${key}"]`);
  if (!label || !body) return;
  label.classList.toggle("folded", Boolean(folded));
  const caret = label.querySelector(".side-caret");
  if (caret) caret.setAttribute("aria-expanded", folded ? "false" : "true");
  body.hidden = Boolean(folded);
  try {
    const map = sideFoldMap();
    map[key] = Boolean(folded);
    localStorage.setItem(SIDE_FOLD_KEY, JSON.stringify(map));
  } catch {
    /* 私隐模式下写不进去：只在这一屏有效，别为了记账把侧栏弄坏 */
  }
  syncFoldDots();
}

/* 收起之后，标题行得顶上那几列看不见的红点：把每个区块的未读加起来挂到标题上。
   归谁的账按"这一行平时挂在哪个区块"算 —— 小组里的工位虽然后端按 bot 记，
   但它平时出现在小组下面，就算小组的。 */
function foldDotTotals() {
  const inCrew = crewMemberIds();
  const totals = { bots: 0, crews: 0, groups: 0, assets: 0 };
  for (const [key, row] of Object.entries(state.unread || {})) {
    const n = Number(row && row.count) || 0;
    if (!n) continue;
    const cut = key.indexOf(":");
    const kind = cut < 0 ? key : key.slice(0, cut);
    const ident = cut < 0 ? "" : key.slice(cut + 1);
    if (kind === "group") totals.groups += n;
    else if (kind === "bot") totals[inCrew.has(ident) ? "crews" : "bots"] += n;
  }
  return totals;
}

/* 只在收起时显示：展开着的时候自己那一行有红点，标题上再来一个就成了两处。
   没有数量就直接藏起来，不占位（展开/收起的行宽不跳）。 */
function syncFoldDots() {
  const totals = foldDotTotals();
  for (const label of document.querySelectorAll(".side-label[data-fold]")) {
    const dot = label.querySelector(".side-unread");
    if (!dot) continue;
    const n = totals[label.dataset.fold] || 0;
    const show = label.classList.contains("folded") && n > 0;
    dot.hidden = !show;
    dot.textContent = n > 99 ? "99+" : String(n);
    dot.title = show ? `${n} 条未读` : "";
  }
}

function initSideFolds() {
  const saved = sideFoldMap();
  for (const label of document.querySelectorAll(".side-label[data-fold]")) {
    const key = label.dataset.fold;
    setSideFold(key, Boolean(saved[key]));
    label.addEventListener("click", (e) => {
      if (e.target.closest(".side-add")) return; // + 是新建，不是折叠
      setSideFold(key, !label.classList.contains("folded"));
    });
  }
}

/* ---------------- 资产库 ---------------- */
// 侧栏只放三个域入口，产品清单不进侧栏（产品会越积越多，铺进去侧栏就废了）。
// 三个入口开的是同一个面板，只是预设筛选不同；产品下拉从库里读，不写死在代码里。

const ASSET_DOMAINS = {
  product: { label: "产品资产", note: "以产品为维度：产品卡 · 说明书 · 动作参考", kind: "", dir: "产品资产" },
  talent: { label: "形象资产", note: "达人 / 数字人 / 漫剧角色：形象卡与参考形象", kind: "image", dir: "形象资产" },
  knowledge: { label: "知识库", note: "口播稿 · 直播话术 · 剧本 · 钩子 · 规程", kind: "text", dir: "知识库" },
};

const ASSET_STATUS_TEXT = { draft: "草稿", approved: "已通过", rejected: "已打回" };
const ASSET_KIND_TEXT = { video: "视频", image: "图片", audio: "音频", text: "文本", file: "文件" };

const assetState = {
  domain: "product", q: "", product: "", kind: "", status: "",
  dir: "", library: null, rows: [], total: 0, products: [], busy: false,
};

/* 文件树：只缓存展开过的层，点开才去问后端（库可能很大，一次全读回来是自杀） */
const assetTree = { nodes: new Map(), open: new Set([""]) };

async function loadTree(rel, force) {
  if (!force && assetTree.nodes.has(rel)) return assetTree.nodes.get(rel);
  const data = await api("/ai/library/tree" + (rel ? "?path=" + encodeURIComponent(rel) : ""));
  assetTree.nodes.set(rel, data);
  return data;
}

/* 跳到某一格：把它和它的祖宗都摊开，用户不用一层层点 */
function openTreePath(rel) {
  assetTree.open.add("");
  const parts = String(rel || "").split("/").filter(Boolean);
  let acc = "";
  for (const part of parts) {
    acc = acc ? `${acc}/${part}` : part;
    assetTree.open.add(acc);
  }
}

function treeRowHtml(rel, name, depth, opts) {
  const pad = 8 + depth * 14;
  const open = assetTree.open.has(rel);
  const active = assetState.dir === rel ? " on" : "";
  const caret = opts.hasKids ? `<span class="asset-caret">${open ? "▾" : "▸"}</span>` : `<span class="asset-caret"></span>`;
  const badge = opts.badge || "";
  const tail = opts.tail || "";
  return `<div class="asset-node${active}" data-rel="${escapeHtml(rel)}" data-kind="${opts.kind || "dir"}"
      data-id="${escapeHtml(opts.id || "")}" style="padding-left:${pad}px">
      ${caret}<span class="asset-node-name">${escapeHtml(name)}</span>${badge}${tail}</div>`;
}

async function treeChildHtml(rel, depth) {
  let data = null;
  try {
    data = await loadTree(rel);
  } catch (_) {
    return "";
  }
  const parts = [];
  for (const d of data.dirs || []) {
    const childRel = rel ? `${rel}/${d.name}` : d.name;
    parts.push(treeRowHtml(childRel, d.name, depth, { hasKids: true, kind: "dir" }));
    if (assetTree.open.has(childRel)) parts.push(await treeChildHtml(childRel, depth + 1));
  }
  for (const f of data.files || []) {
    const badge = f.in_db ? "" : `<span class="asset-badge">未入库</span>`;
    parts.push(treeRowHtml(`${rel}|${f.path}`, f.name, depth, {
      hasKids: false, kind: "file", id: f.id, badge, tail: "",
    }));
  }
  return parts.join("");
}

async function paintAssetTree() {
  const box = $("#assetTree");
  if (!box) return;
  try {
    if (!assetState.library) assetState.library = await api("/ai/library");
  } catch (_) {
    assetState.library = assetState.library || null;
  }
  box.innerHTML = `<div class="asset-tree-root">${
    escapeHtml((assetState.library && assetState.library.root) || "资产库")
  }</div>` + await treeChildHtml("", 0);
}

function assetPaneOpen() {
  const pane = $("#assetPane");
  return Boolean(pane) && !pane.hidden;
}

function paintAssetTitle() {
  const meta = ASSET_DOMAINS[assetState.domain];
  $("#whoName").textContent = "资产库 · " + meta.label;
  $("#whoRole").textContent = meta.note;
}

function paintAssetNav() {
  for (const row of $$("[data-asset-domain]")) {
    row.classList.toggle("active", row.dataset.assetDomain === assetState.domain);
  }
  for (const tab of $$("#assetTabs .asset-tab")) {
    tab.classList.toggle("on", tab.dataset.domain === assetState.domain);
  }
}

function paintAssetHint() {
  const meta = ASSET_DOMAINS[assetState.domain];
  // 标题行已经说了这个域是什么，这里只留"人在哪一格、有几条"
  const bits = [assetState.dir ? assetState.dir.replace(/\//g, "\\") : meta.label];
  bits.push(`${assetState.total} 条`);
  if (assetState.q) bits.push(`含「${assetState.q}」`);
  $("#assetHint").textContent = bits.join(" · ");
}

/* 产品下拉按品牌分组：品牌是数据，前端只认后端给的 brand_name，不写任何品牌名 */
function assetProductLabel(row) {
  if (!row.registered) return `${row.product_id}（${Number(row.count) || 0}·未建号）`;
  const name = row.name || row.product_id;
  return Number(row.count) ? `${name}（${Number(row.count) || 0}）` : name;
}

function paintAssetProductSelect() {
  const sel = $("#assetProduct");
  if (!sel) return;
  const all = "全部产品";
  const groups = new Map();
  for (const row of assetState.products) {
    const key = row.registered
      ? (row.brand_name || row.brand_id || "未分品牌")
      : "未建产品号（旧值）";
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(row);
  }
  const opts = [...groups]
    .map(([label, rows]) => `<optgroup label="${escapeHtml(label)}">${
      rows.map((r) => `<option value="${escapeHtml(r.product_id)}">${escapeHtml(assetProductLabel(r))}</option>`).join("")
    }</optgroup>`)
    .join("");
  sel.innerHTML = `<option value="">${all}</option>` + opts;
  sel.value = assetState.product;
  const dl = $("#assetProductList");
  if (dl) {
    dl.innerHTML = assetState.products
      .map((r) => `<option value="${escapeHtml(r.product_id)}">${escapeHtml(assetProductLabel(r))}</option>`)
      .join("");
  }
  const brands = [];
  for (const row of assetState.products) {
    if (row.registered && row.brand_name && !brands.includes(row.brand_name)) brands.push(row.brand_name);
  }
  const bdl = $("#assetBrandList");
  if (bdl) bdl.innerHTML = brands.map((b) => `<option value="${escapeHtml(b)}"></option>`).join("");
}

/* 提示行里显示产品名而不是号：人看名字，机器认号 */
function assetProductName(pid) {
  const hit = assetState.products.find((r) => r.product_id === pid);
  if (!hit) return pid;
  return hit.registered ? (hit.name || pid) : pid;
}

/* 侧栏三个入口下面那行小字：数字来自库里，不是写死的 */
function paintAssetCounts(counts) {
  for (const [domain, n] of Object.entries(counts || {})) {
    const el = document.querySelector(`[data-asset-count="${domain}"]`);
    if (el) el.textContent = `${n} 条`;
  }
}

async function loadAssetCounts() {
  try {
    const [prod, stats] = await Promise.all([api("/ai/assets/products"), api("/ai/assets/stats")]);
    assetState.products = prod.rows || [];
    const byKind = (stats && stats.by_kind) || {};
    paintAssetCounts({
      product: assetState.products.reduce((n, r) => n + (Number(r.count) || 0), 0),
      talent: Number(byKind.image || 0),
      knowledge: Number(byKind.text || 0),
    });
    paintAssetProductSelect();
  } catch (_) {
    /* 读不到就留着上一条数，不把侧栏弄成错误页 */
  }
}

async function openAssets(domain) {
  assetState.domain = ASSET_DOMAINS[domain] ? domain : "product";
  assetState.q = "";
  assetState.product = "";
  assetState.kind = ASSET_DOMAINS[assetState.domain].kind;
  assetState.status = "";
  assetState.rows = [];
  assetState.total = 0;
  // 选哪个 tab 就在树里站到对应分支上：树和列表说同一件事；别的分支收起来，别留一堆展开的旧路径
  assetState.dir = ASSET_DOMAINS[assetState.domain].dir;
  assetTree.nodes.clear();
  assetTree.open = new Set([""]);
  openTreePath(assetState.dir);
  $("#assetQ").value = "";
  $("#assetKind").value = assetState.kind;
  $("#assetStatus").value = "";
  $("#assetProduct").value = "";
  $("#chatPane").hidden = true;
  $("#assetPane").hidden = false;
  paintAssetNav();
  paintAssetTitle();
  paintAssetHint();
  await loadAssetCounts();
  await loadAssets();
  await paintAssetTree();
}

/* 回到任何会话都要退出资产库：否则消息区留着，看着像点错了 */
function closeAssets() {
  if (!assetPaneOpen()) return;
  $("#assetPane").hidden = true;
  $("#chatPane").hidden = false;
  for (const row of $$("[data-asset-domain]")) row.classList.remove("active");
}

function fmtDuration(sec) {
  const n = Number(sec) || 0;
  if (!n) return "";
  const m = Math.floor(n / 60);
  const s = Math.round(n % 60);
  return `${m}:${String(s).padStart(2, "0")}`;
}

function assetCardHtml(row) {
  const kind = row.kind || "file";
  const canThumb = kind === "video" || kind === "image";
  const id = escapeHtml(row.id);
  const thumb = canThumb
    ? `<img src="${escapeHtml(mediaUrl(`/ai/assets/${encodeURIComponent(row.id)}/thumb`))}" alt="" loading="lazy" />`
    : `<span class="ph">${escapeHtml(ASSET_KIND_TEXT[kind] || kind)}</span>`;
  const dur = kind === "video" && row.duration ? `<span class="asset-dur">${fmtDuration(row.duration)}</span>` : "";
  const name = String(row.path || row.id || "").split(/[\\/]/).pop() || row.id;
  const sub = [ASSET_KIND_TEXT[kind] || kind];
  if (row.product_id) sub.push(assetProductName(row.product_id));
  if (row.bytes) sub.push(`${Math.max(1, Math.round(Number(row.bytes) / 1024))} KB`);
  const st = row.status || "draft";
  const stHtml = `<span class="st-${escapeHtml(st)}">${escapeHtml(ASSET_STATUS_TEXT[st] || st)}</span>`;
  const tags = (row.tags || []).slice(0, 4)
    .map((t) => `<span>${escapeHtml(t.name)}</span>`)
    .join("");
  const snippet = String(row.text || "").replace(/\s+/g, " ").trim().slice(0, 60);
  const thumbBox = canThumb
    ? `<div class="asset-thumb" data-img="${id}">${thumb}${dur}</div>`
    : `<div class="asset-thumb">${thumb}</div>`;
  return `<div class="asset-card" data-id="${id}" title="${escapeHtml(row.path || "")}">
    ${thumbBox}
    <div class="asset-meta">
      <div class="asset-n">${escapeHtml(name)}</div>
      <div class="asset-sub">${sub.map((v) => escapeHtml(v)).join(" · ")} · ${stHtml}</div>
      ${snippet ? `<div class="asset-sub">${escapeHtml(snippet)}</div>` : ""}
      ${tags ? `<div class="asset-tags">${tags}</div>` : ""}
    </div>
  </div>`;
}

function renderAssets() {
  const grid = $("#assetGrid");
  if (!assetState.rows.length) {
    const meta = ASSET_DOMAINS[assetState.domain];
    const tip = assetState.domain === "product"
      ? "还没有归到产品名下。用资产库标题行右侧的 + 把某个产品的素材目录收进来，收的时候填上产品编码。"
      : `「${meta.label}」里还没有素材。可以先用 + 收目录，再按上面这排条件筛。`;
    grid.innerHTML = `<div class="empty" style="grid-column:1/-1"><span>${escapeHtml(tip)}</span></div>`;
    return;
  }
  grid.innerHTML = assetState.rows.map(assetCardHtml).join("");
  // 封面拿不到（没 ffmpeg、或视频抽帧失败）就把图撤掉，只留底色，不留破图标
  for (const img of $$("#assetGrid .asset-thumb img")) {
    img.addEventListener("error", () => img.remove());
  }
}

/* ---------------- 预览：看原件 ---------------- */

let assetViewId = "";

function closeAssetView() {
  const box = $("#assetView");
  if (!box) return;
  box.hidden = true;
  assetViewId = "";
  const body = $("#assetViewBody");
  if (body) body.innerHTML = "";
}

async function openAssetView(id) {
  const box = $("#assetView");
  const body = $("#assetViewBody");
  if (!box || !body || !id) return;
  assetViewId = id;
  const raw = `/ai/assets/${encodeURIComponent(id)}/raw`;
  const rawUrl = mediaUrl(raw);
  $("#assetViewName").textContent = "读取中…";
  $("#assetViewPath").textContent = "";
  $("#btnAssetDownload").setAttribute("href", mediaUrl(raw + "?dl=1"));
  box.hidden = false;
  body.innerHTML = `<div class="asset-view-empty">读取中…</div>`;
  try {
    const row = await api(`/ai/assets/${encodeURIComponent(id)}`);
    if (assetViewId !== id) return;
    $("#assetViewName").textContent = String(row.path || row.id || "").split(/[\\/]/).pop() || row.id;
    $("#assetViewPath").textContent = row.path || "";
    const kind = row.kind || "file";
    if (kind === "image") {
      body.innerHTML = `<img src="${rawUrl}" alt="" />`;
    } else if (kind === "video") {
      body.innerHTML = `<video controls autoplay src="${rawUrl}"></video>`;
    } else if (kind === "audio") {
      body.innerHTML = `<audio controls src="${rawUrl}"></audio>`;
    } else if (kind === "text") {
      // 文本就地看：只取前 20 万字符，超大文件不往浏览器里灌
      const text = await fetch(rawUrl).then((r) => r.text());
      if (assetViewId !== id) return;
      body.innerHTML = `<pre>${escapeHtml(text.slice(0, 200000))}</pre>`;
    } else {
      body.innerHTML = `<div class="asset-view-empty">这个类型浏览器里放不了。<br />点上面的「下载」，或「在文件夹中显示」。</div>`;
    }
  } catch (err) {
    if (assetViewId !== id) return;
    body.innerHTML = `<div class="asset-view-empty">打不开：${escapeHtml(err.message)}</div>`;
  }
}

async function revealAsset() {
  if (!assetViewId) return;
  try {
    await post(`/ai/assets/${encodeURIComponent(assetViewId)}/reveal`, {});
  } catch (err) {
    toast(`打不开文件管理器：${err.message}`);
  }
}

function assetMatchQ(row, q) {
  if (!q) return true;
  const t = q.toLowerCase();
  const text = [row.path, row.text, row.id].join(" ").toLowerCase();
  if (text.includes(t)) return true;
  return (row.tags || []).some((tag) => String(tag.name || "").toLowerCase().includes(t));
}

async function loadAssets() {
  if (assetState.busy) return;
  assetState.busy = true;
  $("#assetGrid").innerHTML = `<div class="empty" style="grid-column:1/-1"><span>读取中…</span></div>`;
  try {
    if (assetState.dir) {
      // 树里选中了某个目录：右边就是"这个目录里有什么"，筛选在本地过一遍
      const data = await api("/ai/assets/in_dir?recursive=1&dir=" + encodeURIComponent(assetState.dir));
      let rows = data.rows || [];
      if (assetState.q) rows = rows.filter((r) => assetMatchQ(r, assetState.q));
      if (assetState.kind) rows = rows.filter((r) => (r.kind || "file") === assetState.kind);
      if (assetState.status) rows = rows.filter((r) => (r.status || "draft") === assetState.status);
      assetState.rows = rows;
      assetState.total = rows.length;
    } else {
      const p = new URLSearchParams();
      if (assetState.q) p.set("q", assetState.q);
      if (assetState.product) p.set("product_id", assetState.product);
      else if (assetState.domain === "product") p.set("has_product", "1");
      if (assetState.kind) p.set("kind", assetState.kind);
      if (assetState.status) p.set("status", assetState.status);
      p.set("limit", "120");
      const data = await api("/ai/assets/list?" + p.toString());
      assetState.rows = data.rows || [];
      assetState.total = Number(data.total) || 0;
    }
    renderAssets();
  } catch (err) {
    $("#assetGrid").innerHTML = `<div class="err" style="grid-column:1/-1">读资产列表失败：${escapeHtml(err.message)}</div>`;
  } finally {
    assetState.busy = false;
    paintAssetHint();
  }
}

let assetQTimer = 0;

function bindAssetPane() {
  const nav = $("#assetNav");
  if (nav) {
    nav.addEventListener("click", (e) => {
      const row = e.target instanceof Element ? e.target.closest("[data-asset-domain]") : null;
      if (!row) return;
      openAssets(row.dataset.assetDomain);
    });
  }
  const tree = $("#assetTree");
  if (tree) {
    tree.addEventListener("click", async (e) => {
      const node = e.target instanceof Element ? e.target.closest(".asset-node") : null;
      if (!node) return;
      if (node.dataset.kind === "file") {
        const id = node.dataset.id || "";
        if (id) openAssetView(id);
        else toast("这个文件还没入库：用标题行右侧的 + 把所在目录收进来，它就有状态了");
        return;
      }
      const rel = node.dataset.rel || "";
      if (assetTree.open.has(rel)) assetTree.open.delete(rel);
      else assetTree.open.add(rel);
      assetState.dir = rel;
      await loadAssets();
      await paintAssetTree();
    });
  }
  const rootBtn = $("#btnAssetRoot");
  if (rootBtn) {
    rootBtn.addEventListener("click", async () => {
      try {
        await post("/ai/library/reveal", { rel: assetState.dir });
      } catch (err) {
        toast(`打不开文件管理器：${err.message}`);
      }
    });
  }
  const tabs = $("#assetTabs");
  if (tabs) {
    tabs.addEventListener("click", (e) => {
      const tab = e.target instanceof Element ? e.target.closest(".asset-tab") : null;
      if (!tab) return;
      openAssets(tab.dataset.domain);
    });
  }
  const q = $("#assetQ");
  if (q) {
    // 边打字边筛：250ms 停手就查一次，和对话里搜东西的手感一致
    q.addEventListener("input", () => {
      clearTimeout(assetQTimer);
      assetQTimer = setTimeout(() => {
        assetState.q = q.value.trim();
        loadAssets();
      }, 250);
    });
  }
  const product = $("#assetProduct");
  if (product) {
    // 选产品＝在树里跳到它那一格，不是把整棵树筛空；清空就回到当前分支根
    product.addEventListener("change", async () => {
      const pid = product.value;
      assetState.product = pid;
      const hit = assetState.products.find((r) => r.product_id === pid);
      assetState.dir = (hit && hit.dir) || ASSET_DOMAINS[assetState.domain].dir;
      openTreePath(assetState.dir);
      await loadAssets();
      await paintAssetTree();
    });
  }
  const kind = $("#assetKind");
  if (kind) {
    kind.addEventListener("change", () => {
      assetState.kind = kind.value;
      loadAssets();
    });
  }
  const status = $("#assetStatus");
  if (status) {
    status.addEventListener("change", () => {
      assetState.status = status.value;
      loadAssets();
    });
  }
  const reload = $("#btnAssetReload");
  if (reload) {
    reload.addEventListener("click", async () => {
      await loadAssetCounts();
      await loadAssets();
    });
  }
  const add = $("#btnAssetAdd");
  if (add) {
    add.addEventListener("click", () => {
      const form = $("#assetAddForm");
      $("#assetAddNote").textContent = "";
      if (form) {
        form.elements.path.value = "";
        form.elements.product_id.value = assetState.product || "";
        form.elements.mode.value = "auto";
        form.elements.recursive.checked = true;
      }
      openDlg($("#assetAdd"));
    });
  }
  const form = $("#assetAddForm");
  if (form) {
    form.addEventListener("submit", (e) => {
      e.preventDefault();
      assetIngest();
    });
  }
  // 点封面看原件：卡片整块可点，缩略图是 result，不是入口本身
  const grid = $("#assetGrid");
  if (grid) {
    grid.addEventListener("click", (e) => {
      const card = e.target instanceof Element ? e.target.closest(".asset-card") : null;
      if (card) openAssetView(card.dataset.id);
    });
  }
  const reveal = $("#btnAssetReveal");
  if (reveal) reveal.addEventListener("click", revealAsset);
  const close = $("#btnAssetViewClose");
  if (close) close.addEventListener("click", closeAssetView);
  const view = $("#assetView");
  if (view) {
    // 点背景关；按在面板里松手落到背景不算（和 dialog 同一套手感）
    let downOnBackdrop = false;
    view.addEventListener("pointerdown", (e) => {
      downOnBackdrop = e.target === view;
    });
    view.addEventListener("click", (e) => {
      if (downOnBackdrop && e.target === view) closeAssetView();
      downOnBackdrop = false;
    });
  }
}

/* 入库：目录就整批扫，文件就收一条。扫描失败（不是目录）时退回收单文件。 */
async function assetIngest() {
  const form = $("#assetAddForm");
  if (!form) return;
  const path = String(form.elements.path.value || "").trim();
  let productId = String(form.elements.product_id.value || "").trim();
  const brand = String(form.elements.brand.value || "").trim();
  const mode = form.elements.mode.value;
  const recursive = Boolean(form.elements.recursive.checked);
  const note = $("#assetAddNote");
  if (!path) {
    note.textContent = "得先给个路径。";
    return;
  }
  note.textContent = "正在收…";
  try {
    // 产品名 + 品牌 → 先让后端把产品号发出来，再按号归户（人不用编号）
    if (brand && productId && !/^b\d+-P\d+$/.test(productId)) {
      const made = await post("/ai/assets/products", { brand, name: productId });
      if (made && made.product_id) productId = made.product_id;
    }
    if (mode !== "file") {
      try {
        const res = await post("/ai/assets/scan", { root: path, recursive, product_id: productId });
        note.textContent = `收完：新增 ${res.added}，跳过 ${res.skipped}，失败 ${res.failed}`;
      } catch (err) {
        if (mode === "scan") throw err;
        await post("/ai/assets/ingest", { path, product_id: productId });
        note.textContent = "收好：1 条";
      }
    } else {
      await post("/ai/assets/ingest", { path, product_id: productId });
      note.textContent = "收好：1 条";
    }
    await loadAssetCounts();
    if (assetPaneOpen()) await loadAssets();
  } catch (err) {
    note.textContent = "没收成：路径不存在，或后端没起来。";
  }
}

/* ---------------- 启动 ---------------- */

(async function boot() {
  // 登录门先过：没登录就只挂遮罩，一行数据都不取（否则满屏 401 报错）
  if (window.MBAuth) {
    const ok = await window.MBAuth.ready();
    if (!ok) return;
  }
  initSideFolds();
  bindAssetPane();
  syncChips();
  syncSend();
  autoGrow();
  watchWake();
  watchBackground();
  // Bot 列表不等 CLI 探测：探测本机十几个 CLI 要几秒，等它首屏就白着。
  const clis = loadClis();
  await loadGroups();
  // 小组先读：Bots 列表要靠它把组内成员过滤掉，顺序反了会先闪一下重复行
  await loadCrews();
  await loadBots();
  if (!state.bots.length) renderHead();
  await clis;
  loadWorkers();
  renderBots();
  renderHead();
  // 侧栏资产库那三行的小字：数从库里来，读不到就先留「—」
  loadAssetCounts();
})();

/* 回到前台就问一次后端：这几件事都会被它接住 ——
   Alt-Tab 回来、最小化还原、任务栏点回来、切标签页、切窗口、锁屏解锁。 */
function watchWake() {
  const poke = () => {
    if (document.hidden) return;
    syncRunning({ quiet: true });
  };
  document.addEventListener("visibilitychange", poke);
  window.addEventListener("focus", poke);
  window.addEventListener("pageshow", poke);
  // 桌面壳里最小化再还原不一定给 focus，兜一层定时对账（很轻：一个 GET）。
  setInterval(() => {
    if (!document.hidden) syncRunning({ quiet: true });
  }, 15000);
}

/* 版本号在侧栏底部那枚按钮上（web/update.js 管），这里不再单独画一行。 */
