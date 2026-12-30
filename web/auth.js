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

  /* ---------- 侧栏用户条 ---------- */
  function paintUser() {
    const chip = document.getElementById("authUser");
    if (!chip) return;
    const s = read();
    if (!s) {
      chip.hidden = true;
      return;
    }
    chip.hidden = false;
    const name = s.nickname || s.account || "已登录";
    chip.querySelector(".auth-name").textContent = name;
    chip.title = `${s.account || ""}${s.is_admin ? "（管理员）" : ""} · 点击退出登录`;
  }

  function bindUser() {
    const chip = document.getElementById("authUser");
    if (!chip) return;
    chip.addEventListener("click", async () => {
      if (!confirm("退出登录？")) return;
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
    });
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
