// 桌面版的「检查更新」入口：启动时静默查一次，之后定时再查；查到新版只提示，不自动下载。
// 在普通浏览器里打开页面时 window.__TAURI__ 不存在，这个文件什么都不做。
(function () {
  const tauri = window.__TAURI__;
  const btn = document.getElementById('btnUpdate');
  if (!tauri || !tauri.core || !btn) return;

  const invoke = tauri.core.invoke;

  // 定时节奏：启动后 10 秒先查一次（让首屏先起来），之后每 6 小时一次。
  const START_DELAY_MS = 10 * 1000;
  const CHECK_EVERY_MS = 6 * 60 * 60 * 1000;
  // 页面刷得太勤时不重复查：距上次检查不到这个间隔就先等。
  const MIN_GAP_MS = 30 * 60 * 1000;

  const IDLE_TEXT = '检查更新';

  let busy = false;      // 正在下载 / 安装：这时绝不能再查，查一次会把已下载的包清掉
  let pending = null;    // 查到但还没处理的新版本
  let inFlight = null;   // 正在跑的那一次检查（并发查重）
  let timer = 0;

  btn.hidden = false;

  function setText(s) {
    btn.textContent = s;
  }

  /* 空闲态：有 pending 就一直显示新版本号，别被一次失败或收尾刷回「检查更新」 */
  function setIdle() {
    btn.classList.toggle('has-update', Boolean(pending));
    setText(pending ? '新版本 ' + pending.version : IDLE_TEXT);
  }

  function reset() {
    busy = false;
    btn.disabled = false;
    setIdle();
  }

  function markFound(info) {
    pending = info;
    btn.hidden = false;
    setIdle();
    // 同一个版本只提醒一次：不然每 6 小时弹一遍，成了骚扰
    const notified = localStorage.getItem('update.notified') || '';
    if (notified !== info.version) {
      localStorage.setItem('update.notified', info.version);
      if (typeof toast === 'function') {
        toast('发现新版本 ' + info.version + '，点左下角更新');
      }
    }
  }

  async function check() {
    // 并发查重：静默查和手动查撞在一起时共用同一次 invoke，别发两份请求。
    if (inFlight) return inFlight;
    inFlight = (async () => {
      try {
        // 这里以前是一句 `if (busy) return null`。按钮自己先把 busy 置真再调 check()，
        // 于是每次手动点都直接返回「没有更新」——一次 check_update 都没真发出去。
        const info = await invoke('check_update');
        localStorage.setItem('update.checkedAt', String(Date.now()));
        if (info) markFound(info);
        else if (!busy) {
          pending = null;
          setIdle();
        }
        return info;
      } finally {
        inFlight = null;
      }
    })();
    return inFlight;
  }

  /* 定时检查：没网、源挂了都静默跳过，不打扰；全部失败也不改按钮文案 */
  async function silentCheck() {
    if (busy) return;
    try {
      await check();
    } catch {
      /* 下次定时再试 */
    }
  }

  function arm() {
    if (timer) clearInterval(timer);
    timer = setInterval(silentCheck, CHECK_EVERY_MS);
  }

  tauri.event
    .listen('update-progress', function (e) {
      const p = e.payload || {};
      if (p.total) {
        setText('下载 ' + Math.floor((p.downloaded / p.total) * 100) + '%');
      } else {
        setText('下载 ' + (p.downloaded / 1048576).toFixed(1) + ' MB');
      }
    })
    .catch(function () {});

  btn.addEventListener('click', async function () {
    if (busy) return;
    busy = true;
    btn.disabled = true;
    setText(pending ? '准备下载…' : '检查中…');

    try {
      // 定时检查已经查到了就直接进下载流程，不再白查一遍
      let info = pending;
      if (!info) info = await check();

      if (!info) {
        setText('已是最新');
        setTimeout(reset, 2000);
        return;
      }

      const notes = (info.notes || '').trim() || '（这个版本没有写更新说明）';
      const go = window.confirm(
        '发现新版本 ' + info.version + '\n\n' + notes + '\n\n现在下载？'
      );
      if (!go) {
        reset();
        return;
      }

      setText('准备下载…');
      await invoke('download_update');

      const install = window.confirm(
        '更新包已下载完成。\n\n现在安装？应用会自动关闭，装完自动打开新版本。\n（你的 Bot、对话和任务数据都在用户数据目录里，不会被覆盖）'
      );
      if (!install) {
        setText('已下载，待安装');
        btn.disabled = false;
        busy = false;
        return;
      }

      setText('安装中…');
      await invoke('install_update');
    } catch (err) {
      window.alert('更新失败：' + (err && err.message ? err.message : err));
      reset();
    }
  });

  // 启动：距上次检查够久就排一次静默检查，然后挂上定时器。
  const since = Date.now() - Number(localStorage.getItem('update.checkedAt') || 0);
  setTimeout(silentCheck, since >= MIN_GAP_MS ? START_DELAY_MS : MIN_GAP_MS - since);
  arm();
})();