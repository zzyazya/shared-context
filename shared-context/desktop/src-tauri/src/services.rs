use crate::runtime::{
    read_broker_endpoint, read_json_file, read_sidecar_endpoint, resolve_runtime, write_json_atomic,
    BrokerHostRegistration, ClientCommand, RuntimeContext,
};
use serde_json::{json, Value};
use std::collections::VecDeque;
use std::env;
use std::fs::File;
use std::io::{BufRead, BufReader, Write};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::OnceLock;
use std::time::Duration;

#[cfg(target_os = "windows")]
use std::os::windows::process::CommandExt;

#[cfg(target_os = "windows")]
const CREATE_NO_WINDOW: u32 = 0x08000000;

fn apply_no_window(cmd: &mut Command) {
    #[cfg(target_os = "windows")]
    {
        cmd.creation_flags(CREATE_NO_WINDOW);
    }
}

fn workbench_prefs_path(ctx: &RuntimeContext) -> PathBuf {
    ctx.mcp_root.join("desktop-workbench.json")
}

pub fn read_sidecar_autostart(ctx: &RuntimeContext) -> bool {
    read_json_file(&workbench_prefs_path(ctx))
        .and_then(|v| v.get("autostart_sidecar")?.as_bool())
        .unwrap_or(true)
}

pub fn read_broker_autostart(ctx: &RuntimeContext) -> bool {
    read_json_file(&ctx.mcp_root.join("broker-host-preference.json"))
        .and_then(|v| v.get("enabled")?.as_bool())
        .unwrap_or(true)
}

pub fn read_close_to_tray(ctx: &RuntimeContext) -> bool {
    read_json_file(&workbench_prefs_path(ctx))
        .and_then(|v| v.get("close_to_tray")?.as_bool())
        .unwrap_or(true)
}

pub fn read_launch_on_login(ctx: &RuntimeContext) -> bool {
    read_json_file(&workbench_prefs_path(ctx))
        .and_then(|v| v.get("launch_on_login")?.as_bool())
        .unwrap_or(true)
}

pub fn read_auto_update(ctx: &RuntimeContext) -> bool {
    read_json_file(&workbench_prefs_path(ctx))
        .and_then(|v| v.get("auto_update")?.as_bool())
        .unwrap_or(true)
}

pub fn set_workbench_pref(key: &str, value: Value) -> Result<Value, String> {
    let ctx = resolve_runtime();
    let path = workbench_prefs_path(&ctx);
    let mut obj = read_json_file(&path)
        .and_then(|v| v.as_object().cloned())
        .unwrap_or_default();
    obj.insert(key.to_string(), value);
    let next = Value::Object(obj);
    write_json_atomic(&path, &next)?;
    Ok(next)
}

fn parse_last_json_line(stdout: &str) -> Option<Value> {
    for line in stdout.lines().rev() {
        let t = line.trim();
        if t.starts_with('{') && t.ends_with('}') {
            if let Ok(v) = serde_json::from_str::<Value>(t) {
                return Some(v);
            }
        }
    }
    serde_json::from_str::<Value>(stdout.trim()).ok()
}

fn run_client_cli(cmd_spec: &ClientCommand, ctx: &RuntimeContext, args: &[&str]) -> Result<Value, String> {
    let mut cmd = Command::new(&cmd_spec.program);
    apply_no_window(&mut cmd);
    for a in &cmd_spec.prefix_args {
        cmd.arg(a);
    }
    cmd.arg("--home").arg(&ctx.home);
    cmd.arg("--team-home").arg(&ctx.team_home);
    for a in args {
        cmd.arg(a);
    }
    cmd.env("SHARED_CONTEXT_AUTOLOAD_ENV_FILES", "0");
    cmd.env("SHARED_CONTEXT_ENV_FILE", ctx.home.join("member.env"));
    if let Some(ref pp) = cmd_spec.python_path {
        let merged = match env::var("PYTHONPATH") {
            Ok(existing) if !existing.trim().is_empty() => format!("{};{}", pp.display(), existing),
            _ => pp.display().to_string(),
        };
        cmd.env("PYTHONPATH", merged);
    }
    let output = cmd
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .output()
        .map_err(|e| format!("spawn_client_failed: {e}"))?;
    let stdout = String::from_utf8_lossy(&output.stdout).to_string();
    let stderr = String::from_utf8_lossy(&output.stderr).to_string();
    if let Some(val) = parse_last_json_line(&stdout) {
        return Ok(val);
    }
    Err(format!(
        "client_cli_invalid_output (code={:?}): {}",
        output.status.code(),
        stderr.chars().take(400).collect::<String>()
    ))
}

pub fn run_broker_host_cli(
    bh: &BrokerHostRegistration,
    action: &str,
    extra_args: &[String],
    stdin_json: Option<&Value>,
) -> Result<Value, String> {
    let mut cmd = Command::new(&bh.python);
    apply_no_window(&mut cmd);
    cmd.current_dir(&bh.source_root);
    cmd.arg("-m")
        .arg("shared_context.broker_host")
        .arg(action)
        .arg("--registration")
        .arg(&bh.registration_path);
    for a in extra_args {
        cmd.arg(a);
    }
    let src_dir = bh.source_root.join("src");
    let merged = match env::var("PYTHONPATH") {
        Ok(existing) if !existing.trim().is_empty() => format!("{};{}", src_dir.display(), existing),
        _ => src_dir.display().to_string(),
    };
    cmd.env("PYTHONPATH", merged);
    cmd.stdout(Stdio::piped()).stderr(Stdio::piped());
    if stdin_json.is_some() {
        cmd.stdin(Stdio::piped());
    } else {
        cmd.stdin(Stdio::null());
    }
    let mut child = cmd
        .spawn()
        .map_err(|e| format!("spawn_broker_host_failed: {e}"))?;
    if let Some(payload) = stdin_json {
        if let Some(mut stdin) = child.stdin.take() {
            let text = serde_json::to_string(payload).unwrap_or_else(|_| "{}".into());
            let _ = stdin.write_all(text.as_bytes());
        }
    }
    let output = child
        .wait_with_output()
        .map_err(|e| format!("wait_broker_host_failed: {e}"))?;
    let stdout = String::from_utf8_lossy(&output.stdout).to_string();
    let stderr = String::from_utf8_lossy(&output.stderr).to_string();
    if let Some(val) = parse_last_json_line(&stdout) {
        return Ok(val);
    }
    Err(format!(
        "broker_host_invalid_output (code={:?}): {}",
        output.status.code(),
        stderr.chars().take(400).collect::<String>()
    ))
}

fn health_http_client() -> Result<&'static reqwest::Client, String> {
    static CLIENT: OnceLock<reqwest::Client> = OnceLock::new();
    if let Some(c) = CLIENT.get() {
        return Ok(c);
    }
    let built = reqwest::Client::builder()
        .timeout(Duration::from_millis(1200))
        .pool_max_idle_per_host(4)
        .no_proxy()
        .build()
        .map_err(|e| e.to_string())?;
    Ok(CLIENT.get_or_init(|| built))
}

async fn probe_http_health(port: u16, token: &str) -> Result<Value, String> {
    let client = health_http_client()?;
    let resp = client
        .get(format!("http://127.0.0.1:{port}/health"))
        .header("Authorization", format!("Bearer {token}"))
        .send()
        .await
        .map_err(|e| e.to_string())?;
    if !resp.status().is_success() {
        return Err(format!("http_{}", resp.status().as_u16()));
    }
    resp.json::<Value>().await.map_err(|e| e.to_string())
}

pub async fn get_services_status() -> Value {
    let ctx = resolve_runtime();
    let sidecar_record = read_json_file(&ctx.home.join("runtime").join("services").join("sidecar.json"));
    let sidecar_log_path = ctx.home.join("logs").join("services").join("sidecar.log");
    let sidecar_autostart = read_sidecar_autostart(&ctx);

    let (sc_running, sc_health, sc_error, sc_port) = match read_sidecar_endpoint(&ctx) {
        Some((port, token)) => match probe_http_health(port, &token).await {
            Ok(health) => (true, Some(health), String::new(), Some(port)),
            Err(err) => (false, None, err, Some(port)),
        },
        None => (false, None, "service_not_started".into(), None),
    };

    let sc_pid = sc_health
        .as_ref()
        .and_then(|h| h.get("service_pid").and_then(|p| p.as_u64()))
        .or_else(|| sidecar_record.as_ref().and_then(|r| r.get("pid").and_then(|p| p.as_u64())));
    let sc_host = sidecar_record
        .as_ref()
        .and_then(|r| r.get("host").and_then(|s| s.as_str()))
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| "127.0.0.1".to_string());
    let sc_started_at = sidecar_record
        .as_ref()
        .and_then(|r| r.get("started_at").and_then(|s| s.as_str()))
        .unwrap_or("");

    let sidecar_json = json!({
        "running": sc_running,
        "status": if sc_running {
            sc_health.as_ref().and_then(|h| h.get("status").and_then(|s| s.as_str())).unwrap_or("ok")
        } else {
            "stopped"
        },
        "pid": sc_pid,
        "host": sc_host,
        "port": sc_port,
        "url": sc_port.map(|p| format!("http://127.0.0.1:{p}")).unwrap_or_default(),
        "started_at": sc_started_at,
        "autostart": sidecar_autostart,
        "log_path": sidecar_log_path.display().to_string(),
        "home": ctx.home.display().to_string(),
        "team_home": ctx.team_home.display().to_string(),
        "client_available": ctx.client_cmd.is_some(),
        "health": sc_health,
        "error": sc_error,
    });

    let broker_json = if let Some(ref bh) = ctx.broker_host {
        let broker_record = read_json_file(&bh.home.join("runtime").join("services").join("broker.json"));
        let broker_log_path = bh.home.join("logs").join("services").join("broker.log");
        let broker_autostart = read_broker_autostart(&ctx);
        let (bk_running, bk_health, bk_error, bk_port) = match read_broker_endpoint(bh) {
            Some((port, token)) => match probe_http_health(port, &token).await {
                Ok(health) => (true, Some(health), String::new(), Some(port)),
                Err(err) => (false, None, err, Some(port)),
            },
            None => (false, None, "broker_not_started".into(), Some(bh.port)),
        };
        let bk_pid = bk_health
            .as_ref()
            .and_then(|h| h.get("service_pid").and_then(|p| p.as_u64()))
            .or_else(|| broker_record.as_ref().and_then(|r| r.get("pid").and_then(|p| p.as_u64())));
        let bk_started_at = broker_record
            .as_ref()
            .and_then(|r| r.get("started_at").and_then(|s| s.as_str()))
            .unwrap_or("");
        json!({
            "is_host": true,
            "running": bk_running,
            "status": if bk_running {
                bk_health.as_ref().and_then(|h| h.get("status").and_then(|s| s.as_str())).unwrap_or("ok")
            } else {
                "stopped"
            },
            "pid": bk_pid,
            "port": bk_port,
            "bind_host": bh.bind_host,
            "central_url": bh.central_url,
            "started_at": bk_started_at,
            "autostart": broker_autostart,
            "log_path": broker_log_path.display().to_string(),
            "home": bh.home.display().to_string(),
            "team_home": bh.team_home.display().to_string(),
            "health": bk_health,
            "error": bk_error,
        })
    } else {
        json!({
            "is_host": false,
            "running": false,
            "status": "not_host",
        })
    };

    json!({
        "status": "ok",
        "close_to_tray": read_close_to_tray(&ctx),
        "launch_on_login": read_launch_on_login(&ctx),
        "sidecar": sidecar_json,
        "broker": broker_json,
    })
}

fn read_sidecar_bind_host(ctx: &RuntimeContext) -> Option<String> {
    let cfg = read_json_file(&ctx.home.join("config.json"))?;
    let configured = cfg
        .get("owner_endpoint")
        .and_then(|o| o.get("host"))
        .and_then(|v| v.as_str())
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty());
    if configured.is_some() {
        return configured;
    }
    let central_enabled = cfg
        .get("central")
        .and_then(|c| c.get("enabled"))
        .and_then(|v| v.as_bool())
        .unwrap_or(false);
    if central_enabled {
        Some("0.0.0.0".to_string())
    } else {
        None
    }
}

pub async fn control_service(target: &str, action: &str) -> Result<Value, String> {
    let target_s = target.trim().to_lowercase();
    let action_s = action.trim().to_lowercase();
    if !matches!(action_s.as_str(), "start" | "stop" | "restart") {
        return Err("invalid_service_action".into());
    }
    let ctx = resolve_runtime();
    let result = tokio::task::spawn_blocking(move || -> Result<Value, String> {
        if target_s == "sidecar" {
            let cmd_spec = ctx
                .client_cmd
                .as_ref()
                .ok_or_else(|| "shared_context_client_not_found".to_string())?;
            let bind_host = read_sidecar_bind_host(&ctx);
            let start_sidecar = || -> Result<Value, String> {
                if let Some(ref host) = bind_host {
                    run_client_cli(cmd_spec, &ctx, &["service", "start", "sidecar", "--host", host.as_str()])
                } else {
                    run_client_cli(cmd_spec, &ctx, &["service", "start", "sidecar"])
                }
            };
            if action_s == "restart" {
                let stopped = run_client_cli(cmd_spec, &ctx, &["service", "stop", "sidecar"]);
                let started = start_sidecar()?;
                return Ok(json!({
                    "status": started.get("status").cloned().unwrap_or(json!("ok")),
                    "target": "sidecar",
                    "action": "restart",
                    "stop": stopped.ok(),
                    "start": started,
                }));
            }
            if action_s == "start" {
                let out = start_sidecar()?;
                return Ok(json!({
                    "status": out.get("status").cloned().unwrap_or(json!("ok")),
                    "target": "sidecar",
                    "action": action_s,
                    "result": out,
                }));
            }
            let out = run_client_cli(cmd_spec, &ctx, &["service", &action_s, "sidecar"])?;
            return Ok(json!({
                "status": out.get("status").cloned().unwrap_or(json!("ok")),
                "target": "sidecar",
                "action": action_s,
                "result": out,
            }));
        }
        if target_s == "broker" {
            let bh = ctx
                .broker_host
                .as_ref()
                .ok_or_else(|| "not_broker_host".to_string())?;
            if action_s == "restart" {
                let stopped = run_broker_host_cli(bh, "stop", &[], None);
                let started = run_broker_host_cli(bh, "start", &[], None)?;
                return Ok(json!({
                    "status": started.get("status").cloned().unwrap_or(json!("ok")),
                    "target": "broker",
                    "action": "restart",
                    "stop": stopped.ok(),
                    "start": started,
                }));
            }
            let out = run_broker_host_cli(bh, &action_s, &[], None)?;
            return Ok(json!({
                "status": out.get("status").cloned().unwrap_or(json!("ok")),
                "target": "broker",
                "action": action_s,
                "result": out,
            }));
        }
        Err("invalid_service_target".into())
    })
    .await
    .map_err(|e| format!("task_join_failed: {e}"))??;

    let refreshed = get_services_status().await;
    Ok(json!({
        "control": result,
        "services": refreshed,
    }))
}

pub fn set_service_autostart(target: &str, enabled: bool) -> Result<Value, String> {
    let ctx = resolve_runtime();
    match target.trim().to_lowercase().as_str() {
        "sidecar" => {
            set_workbench_pref("autostart_sidecar", json!(enabled))?;
            Ok(json!({ "status": "ok", "target": "sidecar", "autostart": enabled }))
        }
        "broker" => {
            if ctx.broker_host.is_none() {
                return Err("not_broker_host".into());
            }
            let path = ctx.mcp_root.join("broker-host-preference.json");
            write_json_atomic(&path, &json!({ "enabled": enabled }))?;
            Ok(json!({ "status": "ok", "target": "broker", "autostart": enabled }))
        }
        _ => Err("invalid_service_target".into()),
    }
}

pub fn read_service_logs(target: &str, lines: usize) -> Result<Value, String> {
    let ctx = resolve_runtime();
    let cap = lines.clamp(10, 600);
    let log_path = match target.trim().to_lowercase().as_str() {
        "sidecar" => ctx.home.join("logs").join("services").join("sidecar.log"),
        "broker" => {
            let bh = ctx.broker_host.as_ref().ok_or_else(|| "not_broker_host".to_string())?;
            bh.home.join("logs").join("services").join("broker.log")
        }
        _ => return Err("invalid_log_target".into()),
    };
    let mut ring: VecDeque<String> = VecDeque::with_capacity(cap);
    let exists = log_path.is_file();
    if exists {
        if let Ok(file) = File::open(&log_path) {
            let reader = BufReader::new(file);
            for line in reader.lines().map_while(Result::ok) {
                if ring.len() == cap {
                    ring.pop_front();
                }
                ring.push_back(line);
            }
        }
    }
    Ok(json!({
        "status": "ok",
        "target": target,
        "log_path": log_path.display().to_string(),
        "exists": exists,
        "lines": ring.into_iter().collect::<Vec<_>>(),
    }))
}

pub async fn run_host_management_action(action: String, payload: Option<Value>) -> Result<Value, String> {
    let ctx = resolve_runtime();
    let bh = ctx.broker_host.ok_or_else(|| "not_broker_host".to_string())?;
    tokio::task::spawn_blocking(move || -> Result<Value, String> {
        let act = action.trim().to_lowercase();
        match act.as_str() {
            "status" | "start" | "stop" | "list-endpoints" | "cleanup-preview" => {
                run_broker_host_cli(&bh, &act, &[], None)
            }
            "revoke-endpoint" => {
                let body = payload.unwrap_or_else(|| json!({}));
                let ep_id = body
                    .get("endpoint_id")
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .trim()
                    .to_string();
                let reason = body
                    .get("reason")
                    .and_then(|v| v.as_str())
                    .unwrap_or("admin_revoked")
                    .trim()
                    .to_string();
                if ep_id.is_empty() {
                    return Err("endpoint_id_required".into());
                }
                run_broker_host_cli(
                    &bh,
                    "revoke-endpoint",
                    &["--endpoint-id".into(), ep_id, "--reason".into(), reason],
                    None,
                )
            }
            "cleanup" => {
                let body = payload.unwrap_or_else(|| json!({}));
                run_broker_host_cli(&bh, "cleanup", &[], Some(&body))
            }
            _ => Err("broker_host_action_invalid".into()),
        }
    })
    .await
    .map_err(|e| format!("task_join_failed: {e}"))?
}

pub fn open_local_path(raw: &str) -> Result<Value, String> {
    let target = Path::new(raw.trim());
    if !target.exists() {
        return Err("path_not_found".into());
    }
    #[cfg(target_os = "windows")]
    {
        let mut cmd = Command::new("explorer.exe");
        if target.is_file() {
            cmd.arg(format!("/select,{}", target.display()));
        } else {
            cmd.arg(target);
        }
        cmd.spawn().map_err(|e| format!("open_explorer_failed: {e}"))?;
    }
    Ok(json!({ "status": "ok", "path": target.display().to_string() }))
}

#[cfg(target_os = "windows")]
const WINDOWS_RUN_KEY: &str = r"HKCU\Software\Microsoft\Windows\CurrentVersion\Run";
#[cfg(target_os = "windows")]
const WINDOWS_RUN_VALUE: &str = "SharedContextWorkbench";

fn resolve_workbench_exe_for_launch(ctx: &RuntimeContext, allow_dev_target: bool) -> Option<PathBuf> {
    let stable_exe = ctx
        .mcp_root
        .join("workbench")
        .join("shared-context-workbench.exe");
    if stable_exe.is_file() {
        return Some(stable_exe);
    }
    if let Some(active_exe) = read_json_file(&ctx.mcp_root.join("shared-context-workbench-active.json"))
        .and_then(|v| v.get("executable").and_then(|s| s.as_str()).map(PathBuf::from))
        .filter(|p| p.is_file())
    {
        return Some(active_exe);
    }
    let current = env::current_exe().ok()?;
    if !allow_dev_target {
        let lower = current.to_string_lossy().to_ascii_lowercase();
        if lower.contains(r"\src-tauri\target\") {
            return None;
        }
    }
    if current.is_file() {
        Some(current)
    } else {
        None
    }
}

pub fn apply_launch_on_login_os(
    ctx: &RuntimeContext,
    enabled: bool,
    allow_dev_target: bool,
) -> Result<Value, String> {
    #[cfg(target_os = "windows")]
    {
        if enabled {
            let Some(exe) = resolve_workbench_exe_for_launch(ctx, allow_dev_target) else {
                return Ok(json!({
                    "status": "skipped",
                    "launch_on_login": true,
                    "reason": "no_installed_workbench_exe",
                }));
            };
            let command_value = format!("\"{}\" --start-hidden", exe.display());
            let mut cmd = Command::new("reg.exe");
            apply_no_window(&mut cmd);
            let out = cmd
                .args([
                    "add",
                    WINDOWS_RUN_KEY,
                    "/v",
                    WINDOWS_RUN_VALUE,
                    "/t",
                    "REG_SZ",
                    "/d",
                    &command_value,
                    "/f",
                ])
                .stdin(Stdio::null())
                .stdout(Stdio::piped())
                .stderr(Stdio::piped())
                .output()
                .map_err(|e| format!("reg_add_failed: {e}"))?;
            if !out.status.success() {
                let err = String::from_utf8_lossy(&out.stderr).trim().to_string();
                return Err(if err.is_empty() { "reg_add_non_zero".into() } else { err });
            }
            return Ok(json!({
                "status": "ok",
                "launch_on_login": true,
                "target": exe.display().to_string(),
                "command": command_value,
            }));
        } else {
            let mut cmd = Command::new("reg.exe");
            apply_no_window(&mut cmd);
            let _ = cmd
                .args(["delete", WINDOWS_RUN_KEY, "/v", WINDOWS_RUN_VALUE, "/f"])
                .stdin(Stdio::null())
                .stdout(Stdio::piped())
                .stderr(Stdio::piped())
                .output();
            return Ok(json!({
                "status": "ok",
                "launch_on_login": false,
            }));
        }
    }
    #[cfg(not(target_os = "windows"))]
    {
        let _ = (ctx, allow_dev_target);
        Ok(json!({
            "status": "unsupported",
            "launch_on_login": enabled,
        }))
    }
}

pub fn set_launch_on_login(enabled: bool) -> Result<Value, String> {
    let ctx = resolve_runtime();
    let _ = set_workbench_pref("launch_on_login", json!(enabled))?;
    apply_launch_on_login_os(&ctx, enabled, true)
}

pub fn sync_launch_on_login_startup() {
    let ctx = resolve_runtime();
    let enabled = read_launch_on_login(&ctx);
    let _ = apply_launch_on_login_os(&ctx, enabled, false);
}

pub fn create_desktop_shortcut() -> Result<Value, String> {
    #[cfg(target_os = "windows")]
    {
        let current_exe = env::current_exe().map_err(|e| format!("current_exe_failed: {e}"))?;
        let ctx = resolve_runtime();
        let stable_exe = ctx
            .mcp_root
            .join("workbench")
            .join("shared-context-workbench.exe");
        let exe = if stable_exe.is_file() {
            stable_exe
        } else {
            current_exe
        };
        let active_wb = ctx.mcp_root.join("shared-context-workbench-active.json");
        let mut active_obj = read_json_file(&active_wb)
            .and_then(|v| v.as_object().cloned())
            .unwrap_or_default();
        active_obj.insert(
            "schema".into(),
            json!("qz_shared_context_workbench_active.v1"),
        );
        active_obj.insert("executable".into(), json!(exe.display().to_string()));
        let _ = write_json_atomic(&active_wb, &Value::Object(active_obj));

        // Create a .lnk pointing to the stable workbench exe and tag its AppUserModelID
        // so Windows taskbar pinning and desktop shortcut always group as one app across updates.
        let target_escaped = exe.display().to_string().replace('\'', "''");
        let workdir_escaped = exe
            .parent()
            .map(|p| p.display().to_string())
            .unwrap_or_default()
            .replace('\'', "''");
        let app_id = crate::WINDOWS_APP_USER_MODEL_ID;
        let ps = format!(
            "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; \
             $ws = New-Object -ComObject WScript.Shell; \
             $desk = [Environment]::GetFolderPath('Desktop'); \
             $lnkPath = Join-Path $desk 'Shared Context 工作台.lnk'; \
             $sc = $ws.CreateShortcut($lnkPath); \
             $sc.TargetPath = '{target_escaped}'; \
             $sc.WorkingDirectory = '{workdir_escaped}'; \
             $sc.IconLocation = '{target_escaped},0'; \
             $sc.Description = 'Shared Context 团队协作工作台'; \
             $sc.Save(); \
             try {{ \
               Add-Type -TypeDefinition @'\n\
using System;\n\
using System.Runtime.InteropServices;\n\
public static class ScAppId {{\n\
  [StructLayout(LayoutKind.Sequential, Pack = 4)]\n\
  struct PROPERTYKEY {{ public Guid fmtid; public uint pid; }}\n\
  [StructLayout(LayoutKind.Explicit)]\n\
  struct PROPVARIANT {{ [FieldOffset(0)] public ushort vt; [FieldOffset(8)] public IntPtr ptr; [FieldOffset(16)] public IntPtr pad; }}\n\
  [ComImport, Guid(\"886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99\"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]\n\
  interface IPropertyStore {{\n\
    int GetCount(out uint cProps);\n\
    int GetAt(uint iProp, out PROPERTYKEY pkey);\n\
    int GetValue(ref PROPERTYKEY key, out PROPVARIANT pv);\n\
    int SetValue(ref PROPERTYKEY key, ref PROPVARIANT pv);\n\
    int Commit();\n\
  }}\n\
  [DllImport(\"shell32.dll\", CharSet = CharSet.Unicode, PreserveSig = true)]\n\
  static extern int SHGetPropertyStoreFromParsingName(string pszPath, IntPtr pbc, uint flags, ref Guid riid, out IPropertyStore ppv);\n\
  public static void Set(string path, string appId) {{\n\
    Guid iid = new Guid(\"886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99\");\n\
    IPropertyStore store;\n\
    if (SHGetPropertyStoreFromParsingName(path, IntPtr.Zero, 2, ref iid, out store) != 0 || store == null) return;\n\
    try {{\n\
      var key = new PROPERTYKEY {{ fmtid = new Guid(\"9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3\"), pid = 5 }};\n\
      var pv = new PROPVARIANT {{ vt = 31, ptr = Marshal.StringToCoTaskMemUni(appId) }};\n\
      try {{ store.SetValue(ref key, ref pv); store.Commit(); }}\n\
      finally {{ Marshal.FreeCoTaskMem(pv.ptr); }}\n\
    }} finally {{ Marshal.ReleaseComObject(store); }}\n\
  }}\n\
}}\n\
'@ -ErrorAction Stop; \
               [ScAppId]::Set($lnkPath, '{app_id}'); \
             }} catch {{ }} \
             Write-Output $lnkPath"
        );
        use base64::Engine as _;
        let utf16_bytes: Vec<u8> = ps
            .encode_utf16()
            .flat_map(|u| u.to_le_bytes())
            .collect();
        let encoded = base64::engine::general_purpose::STANDARD.encode(&utf16_bytes);
        let mut cmd = Command::new("powershell.exe");
        apply_no_window(&mut cmd);
        let out = cmd
            .args(["-NoProfile", "-NonInteractive", "-EncodedCommand", &encoded])
            .output()
            .map_err(|e| format!("create_shortcut_failed: {e}"))?;
        if !out.status.success() {
            return Err(String::from_utf8_lossy(&out.stderr).trim().to_string());
        }
        let shortcut_path = String::from_utf8_lossy(&out.stdout).trim().to_string();
        return Ok(json!({
            "status": "ok",
            "shortcut_path": shortcut_path,
            "target": exe.display().to_string(),
        }));
    }
    #[cfg(not(target_os = "windows"))]
    {
        Err("desktop_shortcut_windows_only".into())
    }
}

pub async fn ensure_autostart_services() {
    let status = get_services_status().await;
    let sc_auto = status["sidecar"]["autostart"].as_bool().unwrap_or(true);
    let sc_run = status["sidecar"]["running"].as_bool().unwrap_or(false);
    if sc_auto && !sc_run {
        let _ = control_service("sidecar", "start").await;
    }
    let is_host = status["broker"]["is_host"].as_bool().unwrap_or(false);
    let bk_auto = status["broker"]["autostart"].as_bool().unwrap_or(false);
    let bk_run = status["broker"]["running"].as_bool().unwrap_or(false);
    if is_host && bk_auto && !bk_run {
        let _ = control_service("broker", "start").await;
    }
}
