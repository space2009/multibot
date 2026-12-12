// 多 Bot 协作系统 · 桌面壳
//
// 壳只干四件事：
//   1. 决定数据目录（%APPDATA%\com.duobao.multibot），起后端时用环境变量传进去
//   2. 拉后端（PyInstaller 打的 onedir，放在 resources/backend）
//   3. 等后端端口通了再开窗口，窗口直接加载它自己的页面
//   4. 退出时把后端进程树收掉，更新前也要先收，否则安装器换不掉文件
//
// 更新逻辑放在 Rust 侧而不是前端插件：前端页面是后端提供的远程页面，
// 走插件命令要额外配 remote capability；包成自定义命令就不用。

#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use std::net::TcpStream;
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::sync::Mutex;
use std::time::{Duration, Instant};

use serde::Serialize;
use tauri::path::BaseDirectory;
use tauri::{AppHandle, Emitter, Manager, RunEvent, WebviewUrl, WebviewWindowBuilder};
use tauri_plugin_updater::{Update, UpdaterExt};

const BACKEND_PORT: u16 = 8790;
const READY_TIMEOUT: Duration = Duration::from_secs(40);

#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

/// 后端进程句柄。退出和更新前都要拿到它。
struct Backend(Mutex<Option<Child>>);

/// 更新的两段式状态：check 拿到 Update，download 拿到安装包字节，install 才真正装。
#[derive(Default)]
struct Pending {
    update: Mutex<Option<Update>>,
    bytes: Mutex<Option<Vec<u8>>>,
}

#[derive(Serialize)]
struct UpdateInfo {
    version: String,
    notes: String,
    date: Option<String>,
}

#[derive(Serialize)]
struct AppInfo {
    version: String,
    data_dir: String,
    backend_ready: bool,
}

fn app_data_dir(app: &AppHandle) -> PathBuf {
    app.path()
        .app_data_dir()
        .unwrap_or_else(|_| PathBuf::from(".").join("MultiBot"))
}

fn port_open() -> bool {
    TcpStream::connect_timeout(
        &format!("127.0.0.1:{BACKEND_PORT}").parse().unwrap(),
        Duration::from_millis(400),
    )
    .is_ok()
}

fn wait_port(timeout: Duration) -> bool {
    let start = Instant::now();
    while start.elapsed() < timeout {
        if port_open() {
            return true;
        }
        std::thread::sleep(Duration::from_millis(250));
    }
    false
}

/// 后端 exe 的位置：打包后在 resources/backend/，开发时退回项目的 dist/。
fn backend_exe(app: &AppHandle) -> Option<PathBuf> {
    let exe_name = if cfg!(windows) {
        "multibot-backend.exe"
    } else {
        "multibot-backend"
    };
    if let Ok(dir) = app.path().resolve("backend", BaseDirectory::Resource) {
        let candidate = dir.join(exe_name);
        if candidate.is_file() {
            return Some(candidate);
        }
    }
    // 开发态：cargo 跑在 src-tauri 下，项目的 dist 在上一层
    let dev = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .parent()?
        .join("dist/multibot-backend")
        .join(exe_name);
    dev.is_file().then_some(dev)
}

fn spawn_backend(app: &AppHandle) -> Result<(), String> {
    let data_dir = app_data_dir(app);
    std::fs::create_dir_all(&data_dir).map_err(|e| format!("建数据目录失败：{e}"))?;

    let exe = backend_exe(app).ok_or_else(|| {
        "找不到后端程序（dist/multibot-backend 或 resources/backend）".to_string()
    })?;

    // 日志留一份，出问题能查；后端自己也会往数据目录写一份
    let log_path = data_dir.join("backend-shell.log");
    let out = std::fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open(&log_path)
        .ok();
    let err = out
        .as_ref()
        .and_then(|f| f.try_clone().ok());

    let mut cmd = Command::new(&exe);
    cmd.arg("--port")
        .arg(BACKEND_PORT.to_string())
        .env("MULTIBOT_DATA", &data_dir)
        .env("MULTIBOT_HOME", data_dir.join("home"))
        .stdin(Stdio::null());
    match (out, err) {
        (Some(o), Some(e)) => {
            cmd.stdout(Stdio::from(o)).stderr(Stdio::from(e));
        }
        _ => {
            cmd.stdout(Stdio::null()).stderr(Stdio::null());
        }
    }
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(CREATE_NO_WINDOW);
    }

    let child = cmd.spawn().map_err(|e| format!("起后端失败：{e}"))?;
    *app.state::<Backend>().0.lock().unwrap() = Some(child);
    Ok(())
}

/// 收掉后端。更新安装前必须调——安装器要替换 exe，进程占着文件就换不动。
fn kill_backend(app: &AppHandle) {
    if let Some(mut child) = app.state::<Backend>().0.lock().unwrap().take() {
        let _ = child.kill();
        let _ = child.wait();
    }
}

#[tauri::command]
fn app_info(app: AppHandle) -> AppInfo {
    AppInfo {
        version: app.package_info().version.to_string(),
        data_dir: app_data_dir(&app).to_string_lossy().to_string(),
        backend_ready: port_open(),
    }
}

#[tauri::command]
async fn check_update(app: AppHandle) -> Result<Option<UpdateInfo>, String> {
    let mut builder = app.updater_builder();
    // 想临时指向别的更新源（本地联调、换仓库）时，设 MULTIBOT_UPDATE_ENDPOINT 即可，不用重编译
    if let Ok(raw) = std::env::var("MULTIBOT_UPDATE_ENDPOINT") {
        if let Ok(url) = raw.parse() {
            builder = builder
                .endpoints(vec![url])
                .map_err(|e| format!("更新地址不合法：{e}"))?;
        }
    }
    let updater = builder.build().map_err(|e| format!("更新器没起来：{e}"))?;
    let found = updater
        .check()
        .await
        .map_err(|e| format!("检查更新失败：{e}"))?;
    let pending = app.state::<Pending>();
    match found {
        Some(update) => {
            let info = UpdateInfo {
                version: update.version.clone(),
                notes: update.body.clone().unwrap_or_default(),
                date: update.date.map(|d| d.to_string()),
            };
            *pending.bytes.lock().unwrap() = None;
            *pending.update.lock().unwrap() = Some(update);
            Ok(Some(info))
        }
        None => Ok(None),
    }
}

/// 只下载不安装。下载完把字节留在内存里等用户确认。
#[tauri::command]
async fn download_update(app: AppHandle) -> Result<(), String> {
    let pending = app.state::<Pending>();
    let update = pending
        .update
        .lock()
        .unwrap()
        .clone()
        .ok_or("没有待下载的更新")?;

    let handle = app.clone();
    let mut downloaded: u64 = 0;
    let bytes = update
        .download(
            move |chunk, total| {
                downloaded += chunk as u64;
                let _ = handle.emit(
                    "update-progress",
                    serde_json::json!({"downloaded": downloaded, "total": total}),
                );
            },
            || {},
        )
        .await
        .map_err(|e| format!("下载失败：{e}"))?;

    *pending.bytes.lock().unwrap() = Some(bytes);
    Ok(())
}

#[tauri::command]
async fn install_update(app: AppHandle) -> Result<(), String> {
    let pending = app.state::<Pending>();
    let update = pending
        .update
        .lock()
        .unwrap()
        .clone()
        .ok_or("没有待安装的更新")?;
    let bytes = pending.bytes.lock().unwrap().take().ok_or("安装包还没下载")?;

    // 先收后端：Windows 安装器在应用退出前就开始替换文件，晚一步就装不上
    kill_backend(&app);

    update.install(bytes).map_err(|e| format!("安装失败：{e}"))?;
    // Windows 上走到这里应用已被安装器接管并退出；非 Windows 才需要手动重启
    #[cfg(not(windows))]
    app.restart();

    #[allow(unreachable_code)]
    Ok(())
}

fn main() {
    let mut builder = tauri::Builder::default();

    // 第二个实例直接激活已有窗口，不再起一套后端（端口会撞）
    builder = builder.plugin(tauri_plugin_single_instance::init(|app, _argv, _cwd| {
        if let Some(w) = app.get_webview_window("main") {
            let _ = w.show();
            let _ = w.set_focus();
        }
    }));

    builder = builder.plugin(tauri_plugin_updater::Builder::new().build());

    let app = builder
        .manage(Backend(Mutex::new(None)))
        .manage(Pending::default())
        .invoke_handler(tauri::generate_handler![
            app_info,
            check_update,
            download_update,
            install_update
        ])
        .setup(|app| {
            let handle = app.handle().clone();

            // 端口已经有人监听：可能是上次没退干净的实例，直接复用，别再起一个
            if !port_open() {
                if let Err(e) = spawn_backend(&handle) {
                    eprintln!("起后端失败：{e}");
                }
            }

            std::thread::spawn(move || {
                let ready = wait_port(READY_TIMEOUT);
                let _ = handle.emit("backend-ready", ready);
                let url = format!("http://127.0.0.1:{BACKEND_PORT}/");
                let _ = WebviewWindowBuilder::new(
                    &handle,
                    "main",
                    WebviewUrl::External(url.parse().expect("后端地址不合法")),
                )
                .title("多 Bot 协作")
                .inner_size(1240.0, 840.0)
                .min_inner_size(900.0, 620.0)
                .center()
                .build();
                if !ready {
                    // 后端起不来时给个能看懂的页面，别留一片白
                    if let Some(w) = handle.get_webview_window("main") {
                        let _ = w.eval(
                            "document.body.innerHTML = '<div style=\"font:14px/1.6 system-ui;padding:40px;color:#ccc;background:#12161c;height:100vh\">后端没有启动成功。请查看数据目录里的 backend-shell.log 与 logs/backend.log。</div>';",
                        );
                    }
                }
            });
            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("Tauri 初始化失败");

    app.run(|handle, event| {
        if let RunEvent::ExitRequested { .. } | RunEvent::Exit = event {
            kill_backend(handle);
        }
    });
}