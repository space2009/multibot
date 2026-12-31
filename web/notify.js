// 消息通知：给人看的那一侧。
//
// 数据的唯一来源是后端的 /ai/notify（落盘在 state/notify.json，由 core/notify.py 记）。
// 这里只干三件事：
//   1. 每 5 秒取一次未读，写进 state.unread —— 侧栏那两列的红点由 app.js 画；
//   2. 你正看着的会话当场标已读（后端不知道窗口状态，"当场看到"只能由这里判）；
//   3. 有新增且窗口不在前台时发系统通知；总数变了就告诉壳刷托盘和任务栏。
//
// 最小化也照样拍：这个文件里没有 document.hidden 早退，那正是两者的区别。
// 在普通浏览器里打开页面时没有 window.__TAURI__，这时只做第 1、2 件事，不报错。
(function () {
  const tauri = window.__TAURI__;
  const POLL_MS = 5000;

  // 上一拍见过的最大时间戳：用来认出"真的多了一条"，不是每次都重弹。
  let lastAt = 0;
  let pushed = -1; // 上次告诉壳的总数：没变就不 invoke
  let asked = false; // 系统通知权限只问一次
  let allowed = false;
  let inFlight = false;
  // 第一拍只认账不弹窗：开机时台账里本来就躺着上次没点开的几条，不能当新消息再弹一遍。
  let seeded = false;

  /* 你此刻是不是正在看这个会话：会话对得上 + 窗口没藏 + 有焦点。 */
  function viewing(kind, ident) {
    const now = kind === "bot" ? state.currentId : state.currentGroupId;
    if (!now || now !== ident) return false;
    return !document.hidden && document.hasFocus();
  }

  function pushTotal(n) {
    if (n === pushed) return;
    pushed = n;
    if (!tauri || !tauri.core) return;
    try {
      // 托盘 tooltip、任务栏红点由壳负责（Windows 上 set_badge_count 不可用，走 overlay icon）
      Promise.resolve(tauri.core.invoke("set_unread", { total: n })).catch(() => {});
    } catch {
      /* 壳里没这个命令：这一版只当没有托盘 */
    }
  }

  async function ensurePermission() {
    if (!tauri || !tauri.notification) return false;
    if (allowed) return true;
    if (asked) return allowed;
    asked = true;
    try {
      let granted = await tauri.notification.isPermissionGranted();
      if (!granted) {
        granted = (await tauri.notification.requestPermission()) === "granted";
      }
      allowed = Boolean(granted);
    } catch {
      allowed = false;
    }
    return allowed;
  }

  function bringUp(fresh) {
    if (!tauri || !tauri.notification) return;
    if (!document.hidden && document.hasFocus()) return; // 人就在这个程序里，别再弹一个
    ensurePermission().then((ok) => {
      if (!ok) return;
      const head = fresh[0] || {};
      const body =
        head.kind === "group"
          ? String(head.preview || head.name || "群里有人说话了")
          : `${head.name || "Bot"}：${String(head.preview || "有新内容")}`;
      try {
        tauri.notification.sendNotification({ title: "MultiBot 协作", body });
      } catch {
        /* 权限被系统收回时静默：红点还在，不打断人 */
      }
    });
  }

  async function readIds(keys) {
    try {
      const data = await post("/ai/notify/read", { ids: keys });
      apply(data, { quiet: true });
    } catch {
      /* 下一拍再对齐，不在这里重试 */
    }
  }

  /* 把后端那一份落到 state.unread；viewing 里的会话不进图，也不进总数。 */
  function apply(data, { quiet = false } = {}) {
    const items = (data && data.items) || [];
    const map = {};
    const seen = [];
    for (const row of items) {
      if (!row || !row.kind || !row.id) continue;
      seen.push(Number(row.at) || 0);
      if (viewing(row.kind, row.id)) continue;
      map[`${row.kind}:${row.id}`] = row;
    }
    state.unread = map;
    renderBots();

    const total = Object.values(map).reduce((n, row) => n + (Number(row.count) || 0), 0);
    if (!quiet && seen.length) lastAt = Math.max(lastAt, Math.max.apply(null, seen));
    pushTotal(total);
    return total;
  }

  async function tick() {
    if (inFlight) return;
    inFlight = true;
    try {
      const data = await api("/ai/notify");
      const items = (data && data.items) || [];
      // 先认"新的"再标已读：标完这一项就从台账里没了，回头分不清谁是新来的。
      const fresh = items.filter(
        (row) => row && Number(row.at || 0) > lastAt && !viewing(row.kind, row.id)
      );
      apply(data);
      const mine = items.filter((row) => viewing(row.kind, row.id));
      if (mine.length) readIds(mine.map((row) => `${row.kind}:${row.id}`));
      if (seeded && fresh.length) bringUp(fresh);
      seeded = true;
    } catch {
      /* 后端刚起 / 重启中：下一拍再说 */
    } finally {
      inFlight = false;
    }
  }

  /* 给 app.js 用：点进某个会话就立刻标已读，不等下一拍。 */
  function notifyRead(kind, ident) {
    if (!kind || !ident) return;
    const key = `${kind}:${ident}`;
    if (!state.unread[key]) return;
    delete state.unread[key];
    renderBots();
    pushTotal(
      Object.values(state.unread).reduce((n, row) => n + (Number(row.count) || 0), 0)
    );
    readIds([key]);
  }
  window.notifyRead = notifyRead;

  setInterval(tick, POLL_MS);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) tick();
  });
  window.addEventListener("focus", tick);
  tick();
})();
