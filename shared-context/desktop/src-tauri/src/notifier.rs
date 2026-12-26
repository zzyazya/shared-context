use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::sync::{Mutex, OnceLock};
use tauri::{AppHandle, Emitter, Manager, PhysicalPosition, PhysicalSize, WebviewUrl, WebviewWindowBuilder};

const NOTIFIER_LABEL: &str = "notifier";
const LOGICAL_WIDTH: f64 = 428.0;
const LOGICAL_HEIGHT: f64 = 248.0;
const MARGIN_LOGICAL: f64 = 18.0;

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PopupNotification {
    pub event_key: String,
    pub event_type: String,
    pub target_module: String,
    pub selected_id: String,
    pub sender: String,
    pub tag: String,
    pub tone: String,
    pub title: String,
    pub summary: String,
    pub meta: String,
    pub timestamp: String,
    pub collaboration_mode: String,
    pub is_preview: bool,
    pub raw_notification: Value,
}

#[derive(Default)]
struct NotifierStore {
    items: Vec<PopupNotification>,
    theme: String,
}

fn store() -> &'static Mutex<NotifierStore> {
    static STORE: OnceLock<Mutex<NotifierStore>> = OnceLock::new();
    STORE.get_or_init(|| {
        Mutex::new(NotifierStore {
            items: Vec::new(),
            theme: "dark".to_string(),
        })
    })
}

pub fn set_theme(app: &AppHandle, dark: bool) {
    let theme_str = if dark { "dark" } else { "light" }.to_string();
    if let Ok(mut guard) = store().lock() {
        guard.theme = theme_str.clone();
    }
    if let Some(win) = app.get_webview_window(NOTIFIER_LABEL) {
        #[cfg(target_os = "windows")]
        apply_notifier_dwm_style(&win, dark);
        let _ = win.emit("notifier-theme", json!({ "theme": theme_str }));
    }
}

pub fn current_state_json() -> Value {
    if let Ok(guard) = store().lock() {
        json!({
            "items": guard.items,
            "theme": if guard.theme.is_empty() { "dark" } else { &guard.theme },
        })
    } else {
        json!({ "items": [], "theme": "dark" })
    }
}

pub fn parse_sse_notification(payload: &Value) -> Option<PopupNotification> {
    let notif = payload.get("notification").unwrap_or(payload);
    let event_type = notif
        .get("event_type")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .trim()
        .to_string();
    if event_type.is_empty() {
        return None;
    }

    let event_key = payload
        .get("event_key")
        .and_then(|v| v.as_str())
        .map(|s| s.to_string())
        .unwrap_or_else(|| {
            let id = notif
                .get("reply_id")
                .or_else(|| notif.get("handoff_id"))
                .or_else(|| notif.get("review_id"))
                .and_then(|v| v.as_str())
                .unwrap_or("unknown");
            format!("{event_type}:{id}")
        });

    let timestamp = notif
        .get("created_at")
        .or_else(|| notif.get("updated_at"))
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .to_string();

    match event_type.as_str() {
        "work_intent_handoff" => {
            let sender = notif
                .get("sender_display_name")
                .or_else(|| notif.get("sender_user_id"))
                .and_then(|v| v.as_str())
                .unwrap_or("同事")
                .to_string();
            let handoff_id = notif
                .get("handoff_id")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string();
            let collab_mode = notif
                .get("collaboration_mode")
                .and_then(|v| v.as_str())
                .unwrap_or("handoff")
                .to_string();
            let title = notif
                .get("title")
                .and_then(|v| v.as_str())
                .unwrap_or("新的协作同步")
                .to_string();
            let summary = notif
                .get("goal")
                .or_else(|| notif.get("next_action"))
                .or_else(|| notif.get("body_text"))
                .and_then(|v| v.as_str())
                .unwrap_or("点击查看完整内容并处理")
                .to_string();

            let bundle = notif.get("change_bundle").filter(|v| v.is_object());
            let (tag, tone, meta) = if let Some(b) = bundle {
                let total = b.get("total_files").and_then(|v| v.as_u64()).unwrap_or(0);
                let patches = b.get("patch_files").and_then(|v| v.as_u64()).unwrap_or(0);
                let xls = b.get("excel_diff_files").and_then(|v| v.as_u64()).unwrap_or(0);
                let mut parts = vec![format!("变更包 {total} 文件")];
                if patches > 0 {
                    parts.push(format!("补丁 {patches}"));
                }
                if xls > 0 {
                    parts.push(format!("配表 {xls}"));
                }
                ("含变更包".to_string(), "accent".to_string(), parts.join(" · "))
            } else {
                let (t, tn) = match collab_mode.as_str() {
                    "notify" => ("通知留言", "success"),
                    "quick_query" => ("轻量问答", "accent"),
                    "collaborate" => ("双向协作", "accent"),
                    _ => ("任务交接", "accent"),
                };
                let ws = notif
                    .get("workspace_id")
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .to_string();
                (t.to_string(), tn.to_string(), ws)
            };

            Some(PopupNotification {
                event_key,
                event_type,
                target_module: "inbox".to_string(),
                selected_id: handoff_id,
                sender,
                tag,
                tone,
                title,
                summary: clean_preview(&summary, 140),
                meta,
                timestamp,
                collaboration_mode: collab_mode,
                is_preview: false,
                raw_notification: notif.clone(),
            })
        }
        "work_intent_reply" => {
            let sender = notif
                .get("author_display_name")
                .or_else(|| notif.get("author_user_id"))
                .and_then(|v| v.as_str())
                .unwrap_or("同事")
                .to_string();
            let handoff_id = notif
                .get("handoff_id")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string();
            let title = notif
                .get("handoff_title")
                .and_then(|v| v.as_str())
                .filter(|s| !s.trim().is_empty())
                .map(|s| format!("回复：{s}"))
                .unwrap_or_else(|| format!("{sender} 发来了协作回传"));
            let summary = notif
                .get("summary")
                .or_else(|| notif.get("details"))
                .and_then(|v| v.as_str())
                .unwrap_or("点击查看完整回传内容")
                .to_string();
            Some(PopupNotification {
                event_key,
                event_type,
                target_module: "inbox".to_string(),
                selected_id: handoff_id,
                sender,
                tag: "协作回传".to_string(),
                tone: "success".to_string(),
                title,
                summary: clean_preview(&summary, 140),
                meta: notif
                    .get("execution_agent")
                    .and_then(|v| v.as_str())
                    .map(|a| format!("via {a}"))
                    .unwrap_or_default(),
                timestamp,
                collaboration_mode: "reply".to_string(),
                is_preview: false,
                raw_notification: notif.clone(),
            })
        }
        "conflict_review_request" => {
            let sender = notif
                .get("requester_display_name")
                .or_else(|| notif.get("requester_user_id"))
                .and_then(|v| v.as_str())
                .unwrap_or("同事")
                .to_string();
            let review_id = notif
                .get("review_id")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string();
            let files: Vec<String> = notif
                .get("files")
                .and_then(|v| v.as_array())
                .map(|arr| {
                    arr.iter()
                        .filter_map(|x| x.as_str().map(|s| s.to_string()))
                        .collect()
                })
                .unwrap_or_default();
            let repo_name = notif
                .get("repo_name")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string();
            let title = format!(
                "冲突预审请求：{} 个重合文件{}",
                files.len().max(1),
                if repo_name.is_empty() {
                    String::new()
                } else {
                    format!(" ({repo_name})")
                }
            );
            let summary = if !files.is_empty() {
                format!("涉及文件：{}", files.iter().take(3).cloned().collect::<Vec<_>>().join("、"))
            } else {
                "有同事正在修改与你重叠的文件，点击前往冲突雷达处理".to_string()
            };
            Some(PopupNotification {
                event_key,
                event_type,
                target_module: "changes".to_string(),
                selected_id: review_id,
                sender,
                tag: "冲突预审".to_string(),
                tone: "warning".to_string(),
                title,
                summary: clean_preview(&summary, 140),
                meta: repo_name,
                timestamp,
                collaboration_mode: "conflict".to_string(),
                is_preview: false,
                raw_notification: notif.clone(),
            })
        }
        "conflict_review_result" => {
            let sender = notif
                .get("peer_display_name")
                .or_else(|| notif.get("peer_user_id"))
                .and_then(|v| v.as_str())
                .unwrap_or("同事")
                .to_string();
            let review_id = notif
                .get("review_id")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string();
            let summary = notif
                .get("summary_preview")
                .or_else(|| notif.get("note"))
                .and_then(|v| v.as_str())
                .unwrap_or("对方已回传冲突预审结果")
                .to_string();
            Some(PopupNotification {
                event_key,
                event_type,
                target_module: "changes".to_string(),
                selected_id: review_id,
                sender: sender.clone(),
                tag: "预审回执".to_string(),
                tone: "success".to_string(),
                title: format!("{sender} 已响应冲突预审"),
                summary: clean_preview(&summary, 140),
                meta: notif
                    .get("repo_name")
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .to_string(),
                timestamp,
                collaboration_mode: "conflict_result".to_string(),
                is_preview: false,
                raw_notification: notif.clone(),
            })
        }
        _ => None,
    }
}

fn clean_preview(raw: &str, max_chars: usize) -> String {
    let compact = raw.split_whitespace().collect::<Vec<_>>().join(" ");
    let chars: Vec<char> = compact.chars().collect();
    if chars.len() <= max_chars {
        compact
    } else {
        format!("{}…", chars[..max_chars.saturating_sub(1)].iter().collect::<String>())
    }
}

pub fn handle_sse_notification(app: &AppHandle, payload: &Value) {
    let Some(card) = parse_sse_notification(payload) else {
        return;
    };
    let main_focused = app
        .get_webview_window("main")
        .map(|w| w.is_visible().unwrap_or(false) && !w.is_minimized().unwrap_or(false) && w.is_focused().unwrap_or(false))
        .unwrap_or(false);
    // When main workbench is unfocused / minimized / in tray, ALWAYS pop the floating bottom-right desktop card!
    if !main_focused {
        push_and_show(app, card);
    }
}

pub fn push_and_show(app: &AppHandle, card: PopupNotification) {
    let is_dark = {
        let mut guard = match store().lock() {
            Ok(g) => g,
            Err(_) => return,
        };
        guard.items.retain(|it| it.event_key != card.event_key);
        guard.items.insert(0, card);
        if guard.items.len() > 20 {
            guard.items.truncate(20);
        }
        guard.theme != "light"
    };

    let state_json = current_state_json();
    let app_handle = app.clone();
    // CRITICAL on Windows WebView2: WebviewWindowBuilder::build() MUST run off the main UI thread,
    // NEVER inside app.run_on_main_thread or a synchronous #[tauri::command], otherwise it deadlocks!
    tauri::async_runtime::spawn_blocking(move || {
        let window = match ensure_notifier_window(&app_handle, is_dark) {
            Some(w) => w,
            None => return,
        };
        position_bottom_right(&window, LOGICAL_WIDTH, LOGICAL_HEIGHT);
        show_no_activate(&window);
        let _ = window.emit("notifier-state", state_json);
    });
}

pub fn dismiss(app: &AppHandle, event_key: &str) {
    let remaining = {
        let mut guard = match store().lock() {
            Ok(g) => g,
            Err(_) => return,
        };
        guard.items.retain(|it| it.event_key != event_key);
        guard.items.len()
    };
    let state_json = current_state_json();
    let app_handle = app.clone();
    tauri::async_runtime::spawn_blocking(move || {
        if let Some(win) = app_handle.get_webview_window(NOTIFIER_LABEL) {
            if remaining == 0 {
                hide_notifier_window(&win);
            } else {
                let _ = win.emit("notifier-state", state_json);
            }
        }
    });
}

pub fn dismiss_all(app: &AppHandle) {
    if let Ok(mut guard) = store().lock() {
        guard.items.clear();
    }
    let app_handle = app.clone();
    tauri::async_runtime::spawn_blocking(move || {
        if let Some(win) = app_handle.get_webview_window(NOTIFIER_LABEL) {
            hide_notifier_window(&win);
        }
    });
}

pub fn resize_notifier(app: &AppHandle, height_logical: f64) {
    let clamped = height_logical.clamp(180.0, 420.0);
    let app_handle = app.clone();
    tauri::async_runtime::spawn_blocking(move || {
        if let Some(win) = app_handle.get_webview_window(NOTIFIER_LABEL) {
            position_bottom_right(&win, LOGICAL_WIDTH, clamped);
        }
    });
}

fn ensure_notifier_window(app: &AppHandle, dark: bool) -> Option<tauri::WebviewWindow> {
    if let Some(existing) = app.get_webview_window(NOTIFIER_LABEL) {
        #[cfg(target_os = "windows")]
        apply_notifier_dwm_style(&existing, dark);
        return Some(existing);
    }

    let bg = if dark {
        tauri::window::Color(21, 27, 38, 255)
    } else {
        tauri::window::Color(255, 255, 255, 255)
    };
    let builder = WebviewWindowBuilder::new(
        app,
        NOTIFIER_LABEL,
        WebviewUrl::App("index.html?window=notifier".into()),
    )
    .title("Shared Context 通知")
    .decorations(false)
    .always_on_top(true)
    .skip_taskbar(true)
    .resizable(false)
    .shadow(true)
    .visible(false)
    .background_color(bg)
    .inner_size(LOGICAL_WIDTH, LOGICAL_HEIGHT);

    match builder.build() {
        Ok(win) => {
            #[cfg(target_os = "windows")]
            apply_notifier_dwm_style(&win, dark);
            Some(win)
        }
        Err(_) => None,
    }
}

#[cfg(target_os = "windows")]
#[repr(C)]
struct WinRect {
    left: i32,
    top: i32,
    right: i32,
    bottom: i32,
}

#[cfg(target_os = "windows")]
#[link(name = "user32")]
extern "system" {
    fn SystemParametersInfoW(
        ui_action: u32,
        ui_param: u32,
        pv_param: *mut std::ffi::c_void,
        f_win_ini: u32,
    ) -> i32;
    fn ShowWindow(hwnd: isize, n_cmd_show: i32) -> i32;
    fn SetWindowPos(
        hwnd: isize,
        hwnd_insert_after: isize,
        x: i32,
        y: i32,
        cx: i32,
        cy: i32,
        u_flags: u32,
    ) -> i32;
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
fn apply_notifier_dwm_style(window: &tauri::WebviewWindow, dark: bool) {
    if let Ok(hwnd) = window.hwnd() {
        let raw_hwnd = hwnd.0 as isize;
        // DWMWA_WINDOW_CORNER_PREFERENCE = 33, DWMWCP_ROUND = 2
        let corner: i32 = 2;
        // DWMWA_BORDER_COLOR = 34 (COLORREF 0x00BBGGRR)
        let border: u32 = if dark { 0x00634536 } else { 0x00E3D0C5 };
        unsafe {
            let _ = DwmSetWindowAttribute(
                raw_hwnd,
                33,
                &corner as *const i32 as *const _,
                std::mem::size_of::<i32>() as u32,
            );
            let _ = DwmSetWindowAttribute(
                raw_hwnd,
                34,
                &border as *const u32 as *const _,
                std::mem::size_of::<u32>() as u32,
            );
        }
    }
}

fn position_bottom_right(window: &tauri::WebviewWindow, width_logical: f64, height_logical: f64) {
    let scale = window.scale_factor().unwrap_or(1.0);
    let w_px = (width_logical * scale).round() as i32;
    let h_px = (height_logical * scale).round() as i32;
    let margin_px = (MARGIN_LOGICAL * scale).round() as i32;

    let _ = window.set_size(PhysicalSize::new(w_px.max(200) as u32, h_px.max(140) as u32));

    #[cfg(target_os = "windows")]
    {
        let mut rect = WinRect {
            left: 0,
            top: 0,
            right: 1920,
            bottom: 1040,
        };
        let ok = unsafe {
            SystemParametersInfoW(
                0x0030, // SPI_GETWORKAREA
                0,
                &mut rect as *mut WinRect as *mut std::ffi::c_void,
                0,
            )
        };
        if ok != 0 {
            let x = rect.right - w_px - margin_px;
            let y = rect.bottom - h_px - margin_px;
            let _ = window.set_position(PhysicalPosition::new(x, y));
            return;
        }
    }

    if let Ok(Some(monitor)) = window.primary_monitor() {
        let sz = monitor.size();
        let pos = monitor.position();
        let x = pos.x + sz.width as i32 - w_px - margin_px;
        let y = pos.y + sz.height as i32 - h_px - margin_px - (48.0 * scale).round() as i32;
        let _ = window.set_position(PhysicalPosition::new(x, y));
    }
}

fn show_no_activate(window: &tauri::WebviewWindow) {
    #[cfg(target_os = "windows")]
    if let Ok(hwnd) = window.hwnd() {
        let raw_hwnd = hwnd.0 as isize;
        unsafe {
            // SW_SHOWNOACTIVATE = 4; HWND_TOPMOST = -1; SWP_NOMOVE|SWP_NOSIZE|SWP_NOACTIVATE|SWP_SHOWWINDOW
            let _ = ShowWindow(raw_hwnd, 4);
            let _ = SetWindowPos(raw_hwnd, -1, 0, 0, 0, 0, 0x0002 | 0x0001 | 0x0010 | 0x0040);
        }
        return;
    }
    let _ = window.show();
}

pub fn hide_notifier_window(window: &tauri::WebviewWindow) {
    #[cfg(target_os = "windows")]
    if let Ok(hwnd) = window.hwnd() {
        let raw_hwnd = hwnd.0 as isize;
        unsafe {
            // SW_HIDE = 0
            let _ = ShowWindow(raw_hwnd, 0);
        }
    }
    let _ = window.hide();
}
