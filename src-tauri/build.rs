fn main() {
    // 把自定义命令登记进 ACL：页面是本地后端提供的远程来源，
    // 只有登记过的命令才能被远程 origin 调用（capability 里再逐条放行）。
    tauri_build::try_build(
        tauri_build::Attributes::new().app_manifest(tauri_build::AppManifest::new().commands(&[
            "app_info",
            "check_update",
            "download_update",
            "install_update",
            "set_unread",
        ])),
    )
    .expect("tauri-build 失败");
}