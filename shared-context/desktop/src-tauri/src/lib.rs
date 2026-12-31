mod bridge;
mod notifier;
mod runtime;
mod services;
mod updater;

use serde_json::{json, Value};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Mutex, OnceLock};
use tauri::menu::{Menu, MenuItem, PredefinedMenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::{AppHandle, Emitter, Manager, WindowEvent};

pub(crate) static APP_EXITING: AtomicBool = AtomicBool::new(false);

fn initial_nav_slot() -> &'static Mutex<Option<Value>> {
    static SLOT: OnceLock<Mutex<Option<Value>>> = OnceLock::new();
    SLOT.get_or_init(|| Mutex::new(None))
}

pub(crate) fn initial_unity_project_slot() -> &'static Mutex<Option<String>> {
    static SLOT: OnceLock<Mutex<Option<String>>> = OnceLock::new();
    SLOT.get_or_init(|| Mutex::new(None))
}

fn parse_nav_args(args: &[String]) -> (Option<String>, Option<String>, Option<String>, bool) {
    let mut module_id: Option<String> = None;
    let mut selected_id: Option<String> = None;
    let mut unity_project: Option<String> = None;
    let mut test_popup = false;

    let mut i = 0;
    while i < args.len() {
        let arg = args[i].as_str();
        if arg == "--module" && i + 1 < args.len() && !args[i + 1].trim().is_empty() {
            module_id = Some(args[i + 1].trim().to_string());
            i += 2;
            continue;
        }
        if arg == "--selected" && i + 1 < args.len() && !args[i + 1].trim().is_empty() {
            selected_id = Some(args[i + 1].trim().to_string());
            i += 2;
            continue;
        }
        if arg == "--unity-project" && i + 1 < args.len() && !args[i + 1].trim().is_empty() {
            unity_project = Some(args[i + 1].trim().to_string());
            i += 2;
            continue;
        }
        if arg == "--test-popup" {
            test_popup = true;
        }
        i += 1;
    }
    (module_id, selected_id, unity_project, test_popup)
}

fn build_nav_payload(
    module_id: &str,
    selected_id: Option<&str>,
    focus_reply: Option<&str>,
) -> Value {
    let mut params = serde_json::Map::new();
    if let Some(sel) = selected_id.filter(|s| !s.trim().is_empty()) {
        params.insert("selected".to_string(), json!(sel));
    }
    if let Some(rep) = focus_reply.filter(|s| !s.trim().is_empty()) {
        params.insert("focusReply".to_string(), json!(rep));
    }
    if !params.is_empty() {
        json!({ "moduleId": module_id, "params": Value::Object(params) })
    } else {
        json!({ "moduleId": module_id })
    }
}

#[tauri::command]
async fn sidecar_request(method: String, path: String, body: Option<Value>) -> Result<Value, String> {
    bridge::sidecar_request(&method, &path, body).await
}

#[tauri::command]
async fn sidecar_media_data_url(handoff_id: String, media_id: String) -> Result<Value, String> {
    bridge::sidecar_media_data_url(&handoff_id, &media_id).await
}

#[tauri::command]
async fn service_status() -> Value {
    services::get_services_status().await
}

#[tauri::command]
async fn service_control(target: String, action: String) -> Result<Value, String> {
    services::control_service(&target, &action).await
}

#[tauri::command]
async fn service_set_autostart(target: String, enabled: bool) -> Result<Value, String> {
    tokio::task::spawn_blocking(move || services::set_service_autostart(&target, enabled))
        .await
        .map_err(|e| format!("task_join_failed: {e}"))?
}

#[tauri::command]
async fn service_logs(target: String, lines: Option<usize>) -> Result<Value, String> {
    tokio::task::spawn_blocking(move || services::read_service_logs(&target, lines.unwrap_or(150)))
        .await
        .map_err(|e| format!("task_join_failed: {e}"))?
}

#[tauri::command]
async fn host_broker_action(action: String, payload: Option<Value>) -> Result<Value, String> {
    services::run_host_management_action(action, payload).await
}

#[tauri::command]
async fn set_close_to_tray(enabled: bool) -> Result<Value, String> {
    tokio::task::spawn_blocking(move || services::set_workbench_pref("close_to_tray", json!(enabled)))
        .await
        .map_err(|e| format!("task_join_failed: {e}"))?
}

#[tauri::command]
async fn set_launch_on_login(enabled: bool) -> Result<Value, String> {
    tokio::task::spawn_blocking(move || services::set_launch_on_login(enabled))
        .await
        .map_err(|e| format!("task_join_failed: {e}"))?
}

#[tauri::command]
async fn set_auto_update(enabled: bool) -> Result<Value, String> {
    tokio::task::spawn_blocking(move || {
        let res = services::set_workbench_pref("auto_update", json!(enabled))?;
        if enabled {
            updater::reset_auto_update_loop_guard();
        }
        Ok(res)
    })
    .await
    .map_err(|e| format!("task_join_failed: {e}"))?
}

#[tauri::command]
async fn open_local_path(path: String) -> Result<Value, String> {
    tokio::task::spawn_blocking(move || services::open_local_path(&path))
        .await
        .map_err(|e| format!("task_join_failed: {e}"))?
}

#[tauri::command]
async fn take_initial_navigation() -> Value {
    let mut nav = if let Ok(mut guard) = initial_nav_slot().lock() {
        guard.take()
    } else {
        None
    };
    let unity_proj = if let Ok(guard) = initial_unity_project_slot().lock() {
        guard.clone()
    } else {
        None
    };
    match (nav.take(), unity_proj) {
        (Some(Value::Object(mut obj)), Some(up)) if !up.trim().is_empty() => {
            obj.insert("unityProject".into(), json!(up));
            Value::Object(obj)
        }
        (Some(v), _) => v,
        (None, Some(up)) if !up.trim().is_empty() => {
            json!({ "unityProject": up })
        }
        _ => Value::Null,
    }
}

#[tauri::command]
async fn notifier_get_state() -> Value {
    notifier::current_state_json()
}

#[tauri::command]
async fn notifier_dismiss(app: AppHandle, event_key: String) -> Value {
    notifier::dismiss(&app, &event_key);
    json!({ "status": "ok" })
}

#[tauri::command]
async fn notifier_dismiss_all(app: AppHandle) -> Value {
    notifier::dismiss_all(&app);
    json!({ "status": "ok" })
}

#[tauri::command]
async fn notifier_resize(app: AppHandle, height: f64) -> Value {
    notifier::resize_notifier(&app, height);
    json!({ "status": "ok" })
}

#[tauri::command]
async fn notifier_open_in_workbench(
    app: AppHandle,
    module_id: String,
    selected_id: Option<String>,
    focus_reply: Option<String>,
    event_key: Option<String>,
) -> Value {
    if let Some(key) = event_key.as_deref().filter(|k| !k.is_empty()) {
        notifier::dismiss(&app, key);
    }
    show_main_window(&app);
    let payload = build_nav_payload(&module_id, selected_id.as_deref(), focus_reply.as_deref());
    let _ = app.emit_to("main", "workbench-navigate", payload);
    json!({ "status": "ok" })
}

#[tauri::command]
async fn notifier_preview_popup(app: AppHandle, payload: Option<Value>) -> Value {
    let raw = payload.unwrap_or_else(|| json!({}));
    let card = notifier::PopupNotification {
        event_key: raw
            .get("event_key")
            .and_then(|v| v.as_str())
            .unwrap_or("preview-demo-card")
            .to_string(),
        event_type: raw
            .get("event_type")
            .and_then(|v| v.as_str())
            .unwrap_or("work_intent_handoff")
            .to_string(),
        target_module: raw
            .get("target_module")
            .and_then(|v| v.as_str())
            .unwrap_or("inbox")
            .to_string(),
        selected_id: raw
            .get("selected_id")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string(),
        sender: raw
            .get("sender")
            .and_then(|v| v.as_str())
            .unwrap_or("乐言")
            .to_string(),
        tag: raw
            .get("tag")
            .and_then(|v| v.as_str())
            .unwrap_or("含变更包")
            .to_string(),
        tone: raw
            .get("tone")
            .and_then(|v| v.as_str())
            .unwrap_or("accent")
            .to_string(),
        title: raw
            .get("title")
            .and_then(|v| v.as_str())
            .unwrap_or("【含完整 Lua 补丁】后室宝箱 1005 金光高度调整与复测交接")
            .to_string(),
        summary: raw
            .get("summary")
            .and_then(|v| v.as_str())
            .unwrap_or("供张永安核对代码，复测时请对比本人和旁观状态，检查取消重开及 89585 的高度表现。")
            .to_string(),
        meta: raw
            .get("meta")
            .and_then(|v| v.as_str())
            .unwrap_or("变更包 3 文件 · 补丁 2 · 配表 1")
            .to_string(),
        timestamp: raw
            .get("timestamp")
            .and_then(|v| v.as_str())
            .unwrap_or("刚刚")
            .to_string(),
        collaboration_mode: raw
            .get("collaboration_mode")
            .and_then(|v| v.as_str())
            .unwrap_or("handoff")
            .to_string(),
        is_preview: raw
            .get("is_preview")
            .and_then(|v| v.as_bool())
            .unwrap_or(true),
        raw_notification: raw,
    };
    notifier::push_and_show(&app, card);
    json!({ "status": "ok" })
}

#[cfg(target_os = "windows")]
pub const WINDOWS_APP_USER_MODEL_ID: &str = "com.qz.shared-context.workbench";

#[cfg(target_os = "windows")]
#[link(name = "kernel32")]
extern "system" {
    fn OpenProcess(dw_desired_access: u32, b_inherit_handle: i32, dw_process_id: u32) -> isize;
    fn WaitForSingleObject(h_handle: isize, dw_milliseconds: u32) -> u32;
    fn CloseHandle(h_object: isize) -> i32;
}

#[cfg(target_os = "windows")]
fn wait_for_previous_workbench_exit() {
    let args: Vec<String> = std::env::args().collect();
    let mut wait_pid: Option<u32> = None;
    let mut i = 0;
    while i < args.len() {
        if args[i] == "--wait-pid" && i + 1 < args.len() {
            if let Ok(pid) = args[i + 1].trim().parse::<u32>() {
                if pid > 0 && pid != std::process::id() {
                    wait_pid = Some(pid);
                }
            }
            break;
        }
        i += 1;
    }
    if let Some(pid) = wait_pid {
        unsafe {
            // SYNCHRONIZE = 0x00100000
            let handle = OpenProcess(0x0010_0000, 0, pid);
            if handle != 0 {
                let _ = WaitForSingleObject(handle, 10_000);
                let _ = CloseHandle(handle);
            }
        }
        // Brief grace pause so Tauri single-instance mutex and image handles fully release
        std::thread::sleep(std::time::Duration::from_millis(150));
    }
}

#[cfg(target_os = "windows")]
#[link(name = "shell32")]
extern "system" {
    fn SetCurrentProcessExplicitAppUserModelID(app_id: *const u16) -> i32;
}

#[cfg(target_os = "windows")]
fn set_windows_app_user_model_id() {
    let wide: Vec<u16> = format!("{WINDOWS_APP_USER_MODEL_ID}\0")
        .encode_utf16()
        .collect();
    unsafe {
        let _ = SetCurrentProcessExplicitAppUserModelID(wide.as_ptr());
    }
}

#[cfg(target_os = "windows")]
#[link(name = "dwmapi")]
extern "system" {
    fn DwmSetWindowAttribute(
        hwnd: isize,
        dw_attribute: u32,
        pv_attribute: *const std::ffi::c_void,
        cb_attribute: u32,
    ) -> i32;
}

#[cfg(target_os = "windows")]
fn apply_windows_titlebar_theme(window: &tauri::WebviewWindow, dark: bool) {
    if let Ok(hwnd) = window.hwnd() {
        let raw_hwnd = hwnd.0 as isize;
        let use_dark: i32 = if dark { 1 } else { 0 };
        // COLORREF is 0x00BBGGRR: dark=#0c0f15 -> 0x00150F0C, light=#f0f3f8 -> 0x00F8F3F0
        let caption_color: u32 = if dark { 0x00150F0C } else { 0x00F8F3F0 };
        let text_color: u32 = if dark { 0x00F9F5F1 } else { 0x002A170F };
        unsafe {
            // DWMWA_USE_IMMERSIVE_DARK_MODE = 20 (Win11 / Win10 20H1+)
            let _ = DwmSetWindowAttribute(
                raw_hwnd,
                20,
                &use_dark as *const i32 as *const _,
                std::mem::size_of::<i32>() as u32,
            );
            // DWMWA_CAPTION_COLOR = 35 (Win11)
            let _ = DwmSetWindowAttribute(
                raw_hwnd,
                35,
                &caption_color as *const u32 as *const _,
                std::mem::size_of::<u32>() as u32,
            );
            // DWMWA_TEXT_COLOR = 36 (Win11)
            let _ = DwmSetWindowAttribute(
                raw_hwnd,
                36,
                &text_color as *const u32 as *const _,
                std::mem::size_of::<u32>() as u32,
            );
        }
    }
}

#[tauri::command]
async fn set_window_theme(app: AppHandle, theme: String) -> Result<Value, String> {
    let dark = theme.trim().to_lowercase() != "light";
    #[cfg(target_os = "windows")]
    if let Some(window) = app.get_webview_window("main") {
        apply_windows_titlebar_theme(&window, dark);
    }
    notifier::set_theme(&app, dark);
    Ok(json!({ "status": "ok", "theme": if dark { "dark" } else { "light" } }))
}

#[tauri::command]
async fn create_desktop_shortcut() -> Result<Value, String> {
    tokio::task::spawn_blocking(services::create_desktop_shortcut)
        .await
        .map_err(|e| format!("task_join_failed: {e}"))?
}

#[tauri::command]
async fn check_for_updates() -> Value {
    updater::check_for_updates().await
}

#[tauri::command]
async fn apply_hot_update(app: AppHandle) -> Result<Value, String> {
    updater::apply_hot_update(app).await
}

#[tauri::command]
async fn get_storage_stats() -> Result<Value, String> {
    tokio::task::spawn_blocking(updater::get_storage_stats)
        .await
        .map_err(|e| format!("task_join_failed: {e}"))
}

#[tauri::command]
async fn prune_local_releases() -> Result<Value, String> {
    tokio::task::spawn_blocking(updater::prune_local_releases)
        .await
        .map_err(|e| format!("task_join_failed: {e}"))
}

fn show_main_window(app: &AppHandle) {
    if let Some(window) = app.get_webview_window("main") {
        let _ = window.unminimize();
        let _ = window.show();
        let _ = window.set_focus();
    }
}

fn trigger_cli_test_popup(app: &AppHandle, selected_id: Option<&str>) {
    let sel = selected_id.unwrap_or("").to_string();
    let card = notifier::PopupNotification {
        event_key: format!("cli-test-popup-{}", if sel.is_empty() { "demo" } else { &sel }),
        event_type: "work_intent_handoff".to_string(),
        target_module: "inbox".to_string(),
        selected_id: sel,
        sender: "乐言".to_string(),
        tag: "含变更包".to_string(),
        tone: "accent".to_string(),
        title: "【含完整 Lua 补丁】后室宝箱 1005 金光高度调整与复测交接".to_string(),
        summary: "供张永安核对代码，复测时请对比本人和旁观状态，检查取消重开及 89585 的高度表现。".to_string(),
        meta: "变更包 3 文件 · 补丁 2 · 配表 1".to_string(),
        timestamp: "刚刚".to_string(),
        collaboration_mode: "handoff".to_string(),
        is_preview: true,
        raw_notification: json!({}),
    };
    notifier::push_and_show(app, card);
}

fn setup_tray(app: &AppHandle) -> tauri::Result<()> {
    let open_i = MenuItem::with_id(app, "open", "打开工作台", true, None::<&str>)?;
    let inbox_i = MenuItem::with_id(app, "inbox", "查看同步协作", true, None::<&str>)?;
    let services_i = MenuItem::with_id(app, "services", "服务与状态", true, None::<&str>)?;
    let sep = PredefinedMenuItem::separator(app)?;
    let restart_sc = MenuItem::with_id(app, "restart_sidecar", "重启本机 Sidecar", true, None::<&str>)?;
    let sep2 = PredefinedMenuItem::separator(app)?;
    let quit_i = MenuItem::with_id(app, "quit", "退出工作台", true, None::<&str>)?;

    let menu = Menu::with_items(
        app,
        &[&open_i, &inbox_i, &services_i, &sep, &restart_sc, &sep2, &quit_i],
    )?;

    let icon = tauri::image::Image::from_bytes(include_bytes!("../icons/32x32.png"))?;
    let _tray = TrayIconBuilder::with_id("main-tray")
        .icon(icon)
        .tooltip("Shared Context 工作台")
        .menu(&menu)
        .show_menu_on_left_click(false)
        .on_menu_event(|app, event| match event.id.as_ref() {
            "open" => show_main_window(app),
            "inbox" => {
                show_main_window(app);
                let _ = app.emit_to("main", "workbench-navigate", json!({ "moduleId": "inbox" }));
            }
            "services" => {
                show_main_window(app);
                let _ = app.emit_to("main", "workbench-navigate", json!({ "moduleId": "services" }));
            }
            "restart_sidecar" => {
                let handle = app.clone();
                tauri::async_runtime::spawn(async move {
                    let _ = services::control_service("sidecar", "restart").await;
                    let _ = handle.emit("sidecar-event", json!({ "event": "service_changed", "data": {} }));
                });
            }
            "quit" => {
                APP_EXITING.store(true, Ordering::SeqCst);
                app.exit(0);
            }
            _ => {}
        })
        .on_tray_icon_event(|tray, event| {
            if let TrayIconEvent::Click {
                button: MouseButton::Left,
                button_state: MouseButtonState::Up,
                ..
            } = event
            {
                show_main_window(tray.app_handle());
            }
        })
        .build(app)?;
    Ok(())
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    #[cfg(target_os = "windows")]
    {
        wait_for_previous_workbench_exit();
        updater::cleanup_old_workbench_binaries();
        set_windows_app_user_model_id();
    }

    tauri::Builder::default()
        .plugin(tauri_plugin_notification::init())
        .plugin(tauri_plugin_single_instance::init(|app, args, _cwd| {
            let (module_id, selected_id, unity_project, test_popup) = parse_nav_args(&args);
            if test_popup {
                trigger_cli_test_popup(app, selected_id.as_deref());
                return;
            }
            show_main_window(app);
            if let Some(project) = unity_project {
                if let Ok(mut guard) = initial_unity_project_slot().lock() {
                    *guard = Some(project.clone());
                }
                let _ = app.emit_to("main", "unity-project-hint", json!({ "projectPath": project }));
            }
            if let Some(mod_id) = module_id {
                let payload = build_nav_payload(&mod_id, selected_id.as_deref(), None);
                let _ = app.emit_to("main", "workbench-navigate", payload);
            }
        }))
        .setup(|app| {
            let cli_args: Vec<String> = std::env::args().collect();
            let start_hidden = cli_args.iter().any(|a| a == "--start-hidden");
            let (module_id, selected_id, unity_project, test_popup) = parse_nav_args(&cli_args);
            if let Some(mod_id) = module_id {
                if let Ok(mut guard) = initial_nav_slot().lock() {
                    *guard = Some(build_nav_payload(&mod_id, selected_id.as_deref(), None));
                }
            }
            if let Some(project_path) = unity_project {
                if let Ok(mut guard) = initial_unity_project_slot().lock() {
                    *guard = Some(project_path);
                }
            }

            if let Some(window) = app.get_webview_window("main") {
                #[cfg(target_os = "windows")]
                apply_windows_titlebar_theme(&window, true);
                if start_hidden {
                    let _ = window.hide();
                } else {
                    let _ = window.show();
                    let _ = window.set_focus();
                }
            }
            setup_tray(app.handle())?;
            let handle = app.handle().clone();
            tauri::async_runtime::spawn(async move {
                let _ = tokio::task::spawn_blocking(services::sync_launch_on_login_startup).await;
                services::ensure_autostart_services().await;
                let _ = handle.emit("sidecar-event", json!({ "event": "service_changed", "data": {} }));
                updater::spawn_auto_update_loop(handle);
            });
            bridge::spawn_sse_bridge(app.handle().clone());

            if test_popup {
                let app_clone = app.handle().clone();
                let sel_clone = selected_id.clone();
                tauri::async_runtime::spawn(async move {
                    tokio::time::sleep(std::time::Duration::from_millis(800)).await;
                    trigger_cli_test_popup(&app_clone, sel_clone.as_deref());
                });
            }
            Ok(())
        })
        .on_window_event(|window, event| {
            if let WindowEvent::CloseRequested { api, .. } = event {
                if APP_EXITING.load(Ordering::SeqCst) {
                    return;
                }
                if window.label() == "notifier" {
                    api.prevent_close();
                    if let Some(w) = window.app_handle().get_webview_window("notifier") {
                        notifier::hide_notifier_window(&w);
                    }
                    return;
                }
                if window.label() == "main" {
                    let ctx = runtime::resolve_runtime();
                    if services::read_close_to_tray(&ctx) {
                        api.prevent_close();
                        let _ = window.hide();
                    }
                }
            }
        })
        .invoke_handler(tauri::generate_handler![
            sidecar_request,
            sidecar_media_data_url,
            service_status,
            service_control,
            service_set_autostart,
            service_logs,
            host_broker_action,
            set_close_to_tray,
            set_launch_on_login,
            set_auto_update,
            set_window_theme,
            open_local_path,
            create_desktop_shortcut,
            check_for_updates,
            apply_hot_update,
            get_storage_stats,
            prune_local_releases,
            take_initial_navigation,
            notifier_get_state,
            notifier_dismiss,
            notifier_dismiss_all,
            notifier_resize,
            notifier_open_in_workbench,
            notifier_preview_popup,
        ])
        .run(tauri::generate_context!())
        .expect("error while running Shared Context Workbench");
}
