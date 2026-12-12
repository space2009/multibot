// 桌面版的「检查更新」入口。
// 在普通浏览器里打开页面时 window.__TAURI__ 不存在，这个文件什么都不做。
(function () {
  const tauri = window.__TAURI__;
  const btn = document.getElementById('btnUpdate');
  if (!tauri || !tauri.core || !btn) return;

  const invoke = tauri.core.invoke;
  let busy = false;

  btn.hidden = false;

  function setText(s) {
    btn.textContent = s;
  }

  function reset() {
    busy = false;
    btn.disabled = false;
    setText('检查更新');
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
    setText('检查中…');

    try {
      const info = await invoke('check_update');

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
})();