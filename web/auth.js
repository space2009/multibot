/* 登录门 + 令牌管家。
 *
 * 浏览器只跟本机后端说话（/ai/auth/*），云端地址和密钥全在后端，前端拿不到也不该拿。
 * 令牌放 localStorage：这是本机单机应用，桌面壳里的 WebView 每次启动都同一份本地存储。
 *
 * 对外只暴露 window.MBAuth：
 *   ready()             —— boot 先 await 它；没登录就挂遮罩，登录成功才继续
 *   headers()           —— { Authorization: "Bearer ..." } 或 {}
 *   wrap(path, opts)    —— 带令牌的 fetch，401 自动换一次新会话再重试
 *   logout()、profile()
 */
(() => {
  const KEY = "mb.auth";
  const LOGIN_ID = "authGate";
  let refreshing = null;
  let timer = 0;

  const read = () => {
    try {
      const raw = JSON.parse(localStorage.getItem(KEY) || "null");
      return raw && typeof raw === "object" ? raw : null;
    } catch {
      return null;
    }
  };
  const write = (session) => {
    const next = { ...session };
    next.expires_at = Date.now() + Number(session.expires_in || 0) * 1000;
    localStorage.setItem(KEY, JSON.stringify(next));
    schedule(next);
    paintUser();
    return next;
  };
  const clear = () => {
    localStorage.removeItem(KEY);
    if (timer) clearTimeout(timer);
    timer = 0;
    paintUser();
  };
  const token = () => {
    const s = read();
    return s && s.access_token ? String(s.access_token) : "";
  };

  /* ---------- 刷新：到期前 2 分钟换一次，换不到就回登录页 ---------- */
  function schedule(session) {
    if (timer) clearTimeout(timer);
    const at = Number(session?.expires_at || 0);
    if (!at) return;
    const delay = Math.max(5000, at - Date.now() - 120000);
    timer = setTimeout(() => {
      refresh().catch(() => {});
    }, delay);
  }

  async function refresh() {
    if (refreshing) return refreshing;
    const s = read();
    if (!s || !s.refresh_token) throw new Error("没得换");
    refreshing = (async () => {
      const res = await fetch("/ai/auth/refresh", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ refresh_token: s.refresh_token }),
      });
      if (!res.ok) {
        const data = await res.json().catch(() => ({}));
        clear();
        throw new Error(data.error || `HTTP ${res.status}`);
      }
      return write(await res.json());
    })();
    try {
      return await refreshing;
    } finally {
      refreshing = null;
    }
  }

  /* ---------- 带令牌请求 ---------- */
  async function wrap(path, options = {}) {
    const send = (tk) =>
      fetch(path, {
        ...options,
        headers: {
          ...(options.headers || {}),
          ...(tk ? { Authorization: `Bearer ${tk}` } : {}),
        },
      });
    let res = await send(token());
    if (res.status !== 401) return res;
    // 一次机会：换新会话再打一次。换不到就摆登录页，别让页面在半死状态乱报错。
    try {
      const next = await refresh();
      res = await send(next.access_token);
    } catch {
      showGate("登录已过期，请重新登录");
    }
    return res;
  }

  /* ---------- 身份确认 ---------- */
  async function me() {
    const tk = token();
    if (!tk) return null;
    const res = await wrap("/ai/auth/me");
    if (!res.ok) return null;
    try {
      return await res.json();
    } catch {
      return null;
    }
  }

  /* ---------- 登录页 ---------- */
  function gateEl() {
    return document.getElementById(LOGIN_ID);
  }

  function note(text) {
    const el = document.querySelector(`#${LOGIN_ID} .gate-note`);
    if (el) el.textContent = text || "";
  }

  function showGate(message) {
    const el = gateEl();
    if (!el) return;
    el.hidden = false;
    document.body.classList.add("gated");
    const input = el.querySelector('input[name="account"]');
    if (message) note(message);
    if (input && !input.value) input.focus();
  }

  function hideGate() {
    const el = gateEl();
    if (!el) return;
    el.hidden = true;
    document.body.classList.remove("gated");
    note("");
  }

  const CODE_TEXT = {
    bad_credentials: "账号或密码不对",
    account_disabled: "这个账号被停用了",
    product_disabled: "这个账号没有本产品的权限",
    rate_limited: "试太多次了，等 10 分钟再试",
    invalid_argument: "账号或密码格式不对",
    offline: "连不上账号服务，检查一下网络",
    internal: "账号服务出了点问题，稍后再试",
  };

  async function submitLogin(event) {
    event.preventDefault();
    const form = event.currentTarget;
    const account = String(form.account.value || "").trim();
    const password = String(form.password.value || "");
    if (!account || !password) {
      note("账号和密码都要填");
      return;
    }
    const btn = form.querySelector("button[type=submit]");
    btn.disabled = true;
    btn.textContent = "登录中…";
    note("");
    try {
      const res = await fetch("/ai/auth/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ account, password }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        note(CODE_TEXT[data.error] || data.detail || `登录失败（HTTP ${res.status}）`);
        return;
      }
      write(data);
      hideGate();
      form.password.value = "";
      // 一次干净启动：登录前页面没取过任何数据，重载最省事也最不会留下半截状态。
      location.reload();
    } catch (err) {
      note(CODE_TEXT.offline);
    } finally {
      btn.disabled = false;
      btn.textContent = "登录";
    }
  }

  function bindGate() {
    const el = gateEl();
    if (!el) return;
    el.querySelector("form")?.addEventListener("submit", submitLogin);
    el.querySelector(".gate-forget")?.addEventListener("click", () => {
      clear();
      note("已清掉本机登录记录，重新登录就行");
    });
  }

  /* ---------- 左下账户入口（图标头像 + 昵称）+ 向上弹的只读面板 ---------- */
  function panelEl() {
    return document.getElementById("authPanel");
  }

  /* 套餐：licenses 里第一条还在有效期内的；都没有就是免费用户 */
  function planText(s) {
    const list = Array.isArray(s && s.licenses) ? s.licenses : [];
    const now = Date.now();
    const live = list.find((it) => {
      if (!it || it.status !== "active") return false;
      if (!it.end_at) return true;
      const t = Date.parse(it.end_at);
      return Number.isNaN(t) ? true : t > now;
    });
    return live && live.plan ? String(live.plan) : "免费用户";
  }

  /* 未读数是 notify.js 的全局 state 现算的，没有那个全局就当 0 */
  function unreadTotal() {
    try {
      if (typeof state === "undefined" || !state || !state.unread) return 0;
      return Object.values(state.unread).reduce((n, r) => n + (Number(r && r.count) || 0), 0);
    } catch {
      return 0;
    }
  }

  function paintTheme(panel) {
    if (!panel) return;
    const cur = window.MBTheme ? window.MBTheme.current() : "light";
    panel.querySelectorAll("[data-theme-mode]").forEach((b) => {
      b.classList.toggle("on", b.getAttribute("data-theme-mode") === cur);
    });
  }

  /* 面板只读：昵称、账号、套餐、积分、未读数、外观。写操作全在云端账户页，这里不搬第二份。 */
  function paintPanel(session) {
    const panel = panelEl();
    if (!panel) return;
    const s = session || read() || {};
    const put = (sel, text) => {
      const el = panel.querySelector(sel);
      if (el) el.textContent = text;
    };
    put(".ap-name", s.nickname || s.account || "已登录");
    put(".ap-account", s.account ? String(s.account) : "");
    put(".ap-plan", planText(s));
    const balance = s.wallet && typeof s.wallet.balance === "number" ? s.wallet.balance : null;
    put(".ap-points b", balance === null ? "—" : String(balance));

    const badge = panel.querySelector(".ap-badge");
    if (badge) {
      const n = unreadTotal();
      badge.hidden = n <= 0;
      badge.textContent = n > 99 ? "99+" : String(n);
    }
    paintTheme(panel);
  }

  function paintUser() {
    const chip = document.getElementById("authUser");
    if (!chip) return;
    const s = read();
    if (!s) {
      chip.hidden = true;
      return;
    }
    chip.hidden = false;
    const name = chip.querySelector(".acct-name");
    const label = s.nickname || s.account || "已登录";
    if (name) name.textContent = label;
    chip.title = `${label}${s.is_admin ? "（管理员）" : ""} · 账户`;
    paintPanel(s);
  }

  let panelShownAt = 0;

  /* 入口在左下角，面板朝上弹；上面放不下才翻到下面 */
  function placePanel(panel, anchor) {
    const pad = 10;
    // 用 offsetWidth/Height：不受 .pop 的 scale(.93) 影响，量到的是真尺寸
    const w = panel.offsetWidth;
    const h = panel.offsetHeight;
    const ar = anchor.getBoundingClientRect();
    let left = ar.left;
    let top = ar.top - h - 7;
    let side = "above";
    if (top < pad) {
      top = Math.min(ar.bottom + 7, Math.max(pad, innerHeight - h - pad));
      side = "below";
    }
    if (left + w > innerWidth - pad) left = innerWidth - w - pad;
    left = Math.max(pad, left);
    panel.style.left = `${left}px`;
    panel.style.top = `${top}px`;
    panel.setAttribute("data-side", side);
    panel.style.setProperty("--ox", `${ar.left + ar.width / 2 - left}px`);
  }

  function togglePanel(force) {
    const panel = panelEl();
    const chip = document.getElementById("authUser");
    if (!panel || !chip) return;
    const show = force === undefined ? !panel.classList.contains("show") : Boolean(force);
    if (!show) {
      panel.classList.remove("show");
      chip.setAttribute("aria-expanded", "false");
      return;
    }
    paintPanel();
    // 先量高度再定位：.show 之前元素是 opacity:0 但仍有布局，直接测就行
    placePanel(panel, chip);
    panel.classList.add("show");
    panelShownAt = Date.now();
    chip.setAttribute("aria-expanded", "true");
  }

  function bindPanelDismiss() {
    document.addEventListener(
      "mousedown",
      (e) => {
        const panel = panelEl();
        if (!panel || !panel.classList.contains("show")) return;
        if (Date.now() - panelShownAt < 220) return;
        if (panel.contains(e.target)) return;
        if (e.target.closest && e.target.closest("#authUser")) return;
        togglePanel(false);
      },
      true
    );
    document.addEventListener("keydown", (e) => {
      if (e.key !== "Escape") return;
      const panel = panelEl();
      if (panel && panel.classList.contains("show")) togglePanel(false);
    });
  }

  /* 账户管理后台：云端地址只存在后端（/ai/auth/status），前端拼好交给 /ai/open 用系统浏览器打开。
     WebView 里 target=_blank 点了没反应，所以不走 window.open。 */
  async function openAccountPage() {
    let base = "";
    try {
      const res = await fetch("/ai/auth/status");
      const data = await res.json();
      base = String((data && data.base_url) || "").replace(/\/+$/, "");
    } catch {
      /* 下面统一提示 */
    }
    togglePanel(false);
    if (!base) {
      if (typeof toast === "function") toast("拿不到账户服务地址，稍后再试");
      return;
    }
    try {
      const res = await fetch(`/ai/open?url=${encodeURIComponent(`${base}/account`)}`);
      const data = await res.json();
      if (data && data.ok) return;
    } catch {
      /* 落到提示 */
    }
    if (typeof toast === "function") toast("浏览器没打开，稍后再试");
  }

  async function doLogout() {
    if (!confirm("退出登录？")) return;
    togglePanel(false);
    try {
      await fetch("/ai/auth/logout", {
        method: "POST",
        headers: { Authorization: `Bearer ${token()}` },
      });
    } catch {
      /* 云端不通也照样本地退出 */
    }
    clear();
    location.reload();
  }

  function bindUser() {
    const chip = document.getElementById("authUser");
    if (!chip) return;
    chip.addEventListener("click", () => togglePanel());
    bindPanelDismiss();

    // 面板里能点的去处都落到云端账户页：客户端只做展示，写操作不搬第二份
    ["authManage", "authSubscribe", "authPoints", "authCenter", "authBilling"].forEach((id) => {
      const el = document.getElementById(id);
      if (el) el.addEventListener("click", () => openAccountPage());
    });

    // 外观三态：亮 / 暗 / 自动
    document.querySelectorAll("[data-theme-mode]").forEach((btn) => {
      btn.addEventListener("click", () => {
        if (window.MBTheme) window.MBTheme.apply(btn.getAttribute("data-theme-mode"));
        paintTheme(panelEl());
      });
    });

    // 没有独立的通知中心：这里只报个未读数，把人指回左侧列表
    const notify = document.getElementById("authNotify");
    if (notify) {
      notify.addEventListener("click", () => {
        const n = unreadTotal();
        togglePanel(false);
        if (typeof toast === "function") {
          toast(n > 0 ? `${n} 条未读，左侧列表带红点的就是` : "没有未读消息");
        }
      });
    }

    const out = document.getElementById("authLogout");
    if (out) out.addEventListener("click", () => doLogout());
  }

  /* ---------- 启动 ---------- */
  async function ready() {
    bindGate();
    bindUser();
    const s = read();
    if (!s || !s.access_token) {
      showGate("");
      return false;
    }
    schedule(s);
    paintUser();
    // 有票就先放行：/me 只在后台核一次，慢网络不该卡住首屏。
    me()
      .then((profile) => {
        if (!profile) {
          clear();
          showGate("登录已失效，请重新登录");
          return;
        }
        if (profile._offline) note("");
        const merged = { ...read(), ...profile };
        if (profile.nickname || profile.account) {
          localStorage.setItem(KEY, JSON.stringify(merged));
          paintUser();
        }
      })
      .catch(() => {});
    return true;
  }

  window.MBAuth = {
    ready,
    headers: () => (token() ? { Authorization: `Bearer ${token()}` } : {}),
    // 图片靠 <img src> 取，带不了请求头：页面把票拼到地址上（后端只对只读图片放行 ?t=）。
    token,
    wrap,
    refresh,
    me,
    logout: () => {
      clear();
      location.reload();
    },
    profile: read,
    showGate,
  };
})();
