use crate::runtime::{
    read_broker_endpoint, read_json_file, resolve_runtime, write_json_atomic, RuntimeContext,
};
use crate::services;
use base64::Engine as _;
use futures_util::StreamExt;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::collections::HashSet;
use std::env;
use std::fs::{self, File, OpenOptions};
use std::io::{Read, Write};
use std::net::{IpAddr, SocketAddr};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, SystemTime, UNIX_EPOCH};
use tauri::{AppHandle, Emitter, Manager};

const AUTO_UPDATE_STARTUP_DELAY_SECS: u64 = 2;
const AUTO_UPDATE_POLL_INTERVAL_SECS: u64 = 120;
const AUTO_UPDATE_COOLDOWN_SECS: u64 = 600;
const AUTO_UPDATE_MAX_CONSECUTIVE_ATTEMPTS: u64 = 2;
const HOT_UPDATE_LOCK_STALE_SECS: u64 = 600;
const DNS_FALLBACK_SCHEMA: &str = "shared_context_dns_fallback.v1";
const DNS_FALLBACK_MAX_AGE_SECS: u64 = 30 * 24 * 3600;
const DNS_FALLBACK_PERSIST_INTERVAL_SECS: u64 = 3600;

fn parse_cacheable_host_port(raw_url: &str) -> Option<(String, u16)> {
    let trimmed = raw_url.trim();
    let (default_port, rest) = if let Some(r) = trimmed.strip_prefix("https://") {
        (443u16, r)
    } else if let Some(r) = trimmed.strip_prefix("http://") {
        (80u16, r)
    } else {
        return None;
    };
    let authority = rest.split('/').next()?.split('?').next()?.split('#').next()?;
    let hostport = authority.rsplit('@').next()?;
    if hostport.starts_with('[') {
        // IPv6 literal, never cached as hostname
        return None;
    }
    let (host_raw, port) = match hostport.rsplit_once(':') {
        Some((h, p)) => (h, p.parse::<u16>().ok()?),
        None => (hostport, default_port),
    };
    let host = host_raw.trim().trim_end_matches('.').to_ascii_lowercase();
    if host.is_empty() || host == "localhost" || host.ends_with(".localhost") {
        return None;
    }
    if host.parse::<IpAddr>().is_ok() {
        return None;
    }
    Some((host, port))
}

fn read_dns_fallback_ip(home: &Path, host: &str) -> Option<IpAddr> {
    let cache_path = home.join("dns-fallback-cache.json");
    let data = read_json_file(&cache_path)?;
    let entry = data.get("entries")?.get(host)?;
    let ip_str = entry.get("ip")?.as_str()?.trim();
    let ip: IpAddr = ip_str.parse().ok()?;
    if ip.is_unspecified() {
        return None;
    }
    let updated_at = entry.get("updated_at").and_then(|v| v.as_u64()).unwrap_or(0);
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0);
    if updated_at > 0 && now.saturating_sub(updated_at) > DNS_FALLBACK_MAX_AGE_SECS {
        return None;
    }
    Some(ip)
}

fn write_dns_fallback_ip(home: &Path, host: &str, ip: IpAddr) {
    if ip.is_unspecified() {
        return;
    }
    let cache_path = home.join("dns-fallback-cache.json");
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0);
    let mut root = read_json_file(&cache_path).unwrap_or_else(|| {
        json!({
            "schema": DNS_FALLBACK_SCHEMA,
            "entries": {}
        })
    });
    if !root.is_object() {
        root = json!({
            "schema": DNS_FALLBACK_SCHEMA,
            "entries": {}
        });
    }
    let entries = root
        .as_object_mut()
        .and_then(|obj| {
            obj.insert("schema".into(), json!(DNS_FALLBACK_SCHEMA));
            if !obj.get("entries").map(|v| v.is_object()).unwrap_or(false) {
                obj.insert("entries".into(), json!({}));
            }
            obj.get_mut("entries")?.as_object_mut()
        });
    let Some(entries_map) = entries else {
        return;
    };
    let ip_str = ip.to_string();
    if let Some(prev) = entries_map.get(host) {
        let prev_ip = prev.get("ip").and_then(|v| v.as_str()).unwrap_or("");
        let prev_ts = prev.get("updated_at").and_then(|v| v.as_u64()).unwrap_or(0);
        if prev_ip == ip_str && now.saturating_sub(prev_ts) < DNS_FALLBACK_PERSIST_INTERVAL_SECS {
            return;
        }
    }
    entries_map.insert(
        host.to_string(),
        json!({
            "ip": ip_str,
            "updated_at": now
        }),
    );
    let _ = write_json_atomic(&cache_path, &root);
}

async fn build_central_http_client_with_fallback(
    home: &Path,
    central_url: &str,
    timeout: Duration,
) -> Result<reqwest::Client, String> {
    let mut builder = reqwest::Client::builder().timeout(timeout);
    if let Some((host, port)) = parse_cacheable_host_port(central_url) {
        let dns_ok = tokio::net::lookup_host((host.as_str(), port))
            .await
            .map(|mut addrs| addrs.next().is_some())
            .unwrap_or(false);
        if !dns_ok {
            if let Some(cached_ip) = read_dns_fallback_ip(home, &host) {
                builder = builder.resolve(&host, SocketAddr::new(cached_ip, port));
            }
        }
    }
    builder
        .build()
        .map_err(|e| format!("http_client_error: {e}"))
}

static UPDATE_IN_PROGRESS: AtomicBool = AtomicBool::new(false);

struct UpdateProgressGuard;

impl UpdateProgressGuard {
    fn try_acquire() -> Option<Self> {
        if UPDATE_IN_PROGRESS
            .compare_exchange(false, true, Ordering::SeqCst, Ordering::SeqCst)
            .is_ok()
        {
            Some(Self)
        } else {
            None
        }
    }
}

impl Drop for UpdateProgressGuard {
    fn drop(&mut self) {
        UPDATE_IN_PROGRESS.store(false, Ordering::SeqCst);
    }
}

struct HotUpdateFileLock {
    path: PathBuf,
}

impl HotUpdateFileLock {
    fn try_acquire(mcp_root: &Path) -> Option<Self> {
        let _ = fs::create_dir_all(mcp_root);
        let path = mcp_root.join("hot-update.lock");
        if let Ok(meta) = fs::metadata(&path) {
            let is_stale = meta
                .modified()
                .ok()
                .and_then(|m| SystemTime::now().duration_since(m).ok())
                .map(|d| d.as_secs() >= HOT_UPDATE_LOCK_STALE_SECS)
                .unwrap_or(true);
            if is_stale {
                let _ = fs::remove_file(&path);
            }
        }
        let mut file = OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(&path)
            .ok()?;
        let now_secs = now_unix_secs();
        let _ = write!(
            file,
            "{{\"owner\":\"workbench\",\"pid\":{},\"epoch\":{}}}\n",
            std::process::id(),
            now_secs
        );
        Some(Self { path })
    }
}

impl Drop for HotUpdateFileLock {
    fn drop(&mut self) {
        let _ = fs::remove_file(&self.path);
    }
}

fn now_unix_secs() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0)
}

fn auto_update_state_path(mcp_root: &Path) -> PathBuf {
    mcp_root.join("auto-update-state.json")
}

fn attempt_key_from_check(check: &Value) -> String {
    let remote = check.get("remote");
    let build = remote
        .and_then(|r| r.get("build_number"))
        .and_then(|v| v.as_u64())
        .unwrap_or(0);
    let wb_sha: String = remote
        .and_then(|r| r.get("artifacts"))
        .and_then(|a| a.get("workbench"))
        .and_then(|w| w.get("sha256"))
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .chars()
        .take(12)
        .collect();
    let cli_sha: String = remote
        .and_then(|r| r.get("artifacts"))
        .and_then(|a| a.get("client"))
        .and_then(|c| c.get("sha256"))
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .chars()
        .take(12)
        .collect();
    format!("workbench:b{build}:{wb_sha}:{cli_sha}")
}

fn is_loop_guard_tripped(mcp_root: &Path, key: &str) -> (bool, bool) {
    let Some(state) = read_json_file(&auto_update_state_path(mcp_root)) else {
        return (false, false);
    };
    let last_key = state
        .get("last_attempt_key")
        .and_then(|v| v.as_str())
        .unwrap_or("");
    if last_key != key {
        return (false, false);
    }
    let attempts = state
        .get("consecutive_attempts")
        .and_then(|v| v.as_u64())
        .unwrap_or(0);
    let last_epoch = state
        .get("last_attempt_epoch")
        .and_then(|v| v.as_u64())
        .unwrap_or(0);
    let paused = attempts >= AUTO_UPDATE_MAX_CONSECUTIVE_ATTEMPTS;
    let in_cooldown = now_unix_secs().saturating_sub(last_epoch) < AUTO_UPDATE_COOLDOWN_SECS;
    (paused, in_cooldown)
}

fn record_auto_update_attempt(mcp_root: &Path, key: &str) {
    let path = auto_update_state_path(mcp_root);
    let mut obj = read_json_file(&path)
        .and_then(|v| v.as_object().cloned())
        .unwrap_or_default();
    let prev_key = obj
        .get("last_attempt_key")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .to_string();
    let prev_attempts = if prev_key == key {
        obj.get("consecutive_attempts")
            .and_then(|v| v.as_u64())
            .unwrap_or(0)
    } else {
        0
    };
    obj.insert("last_attempt_key".into(), json!(key));
    obj.insert("consecutive_attempts".into(), json!(prev_attempts + 1));
    obj.insert("last_attempt_epoch".into(), json!(now_unix_secs()));
    let _ = write_json_atomic(&path, &Value::Object(obj));
}

fn record_auto_update_synced(mcp_root: &Path, build_number: u64) {
    let path = auto_update_state_path(mcp_root);
    let mut obj = read_json_file(&path)
        .and_then(|v| v.as_object().cloned())
        .unwrap_or_default();
    let had_attempts = obj
        .get("consecutive_attempts")
        .and_then(|v| v.as_u64())
        .unwrap_or(0)
        > 0;
    let prev_build = obj
        .get("last_synced_build")
        .and_then(|v| v.as_u64())
        .unwrap_or(0);
    if !had_attempts && prev_build == build_number {
        return;
    }
    obj.insert("consecutive_attempts".into(), json!(0));
    obj.insert("last_attempt_key".into(), json!(""));
    obj.insert("last_error".into(), json!(""));
    if build_number > 0 {
        obj.insert("last_synced_build".into(), json!(build_number));
    }
    let _ = write_json_atomic(&path, &Value::Object(obj));
}

fn record_auto_update_error(mcp_root: &Path, err: &str) {
    let path = auto_update_state_path(mcp_root);
    let mut obj = read_json_file(&path)
        .and_then(|v| v.as_object().cloned())
        .unwrap_or_default();
    obj.insert("last_error".into(), json!(err));
    obj.insert("last_error_epoch".into(), json!(now_unix_secs()));
    let _ = write_json_atomic(&path, &Value::Object(obj));
}

pub fn reset_auto_update_loop_guard() {
    let ctx = resolve_runtime();
    let path = auto_update_state_path(&ctx.mcp_root);
    if let Some(mut obj) = read_json_file(&path).and_then(|v| v.as_object().cloned()) {
        obj.insert("consecutive_attempts".into(), json!(0));
        obj.insert("last_attempt_key".into(), json!(""));
        obj.insert("last_error".into(), json!(""));
        let _ = write_json_atomic(&path, &Value::Object(obj));
    }
}

#[cfg(target_os = "windows")]
use std::os::windows::process::CommandExt;

#[cfg(target_os = "windows")]
const CREATE_NO_WINDOW: u32 = 0x08000000;
#[cfg(target_os = "windows")]
const CREATE_NEW_PROCESS_GROUP: u32 = 0x00000200;

pub fn cleanup_old_workbench_binaries() {
    let ctx = resolve_runtime();
    let stable_dir = ctx.mcp_root.join("workbench");
    for name in [
        "shared-context-workbench.old.exe",
        "shared-context-workbench.new.exe",
    ] {
        let candidate = stable_dir.join(name);
        if candidate.is_file() {
            let _ = fs::remove_file(&candidate);
        }
    }
    if let Ok(cur) = env::current_exe() {
        if let Some(parent) = cur.parent() {
            let old = parent.join("shared-context-workbench.old.exe");
            if old.is_file() {
                let _ = fs::remove_file(&old);
            }
        }
    }
}

fn sha256_file(path: &Path) -> Result<String, String> {
    let mut file = File::open(path).map_err(|e| format!("open_failed: {e}"))?;
    let mut hasher = Sha256::new();
    let mut buf = [0u8; 256 * 1024];
    loop {
        let n = file.read(&mut buf).map_err(|e| format!("read_failed: {e}"))?;
        if n == 0 {
            break;
        }
        hasher.update(&buf[..n]);
    }
    Ok(hex::encode(hasher.finalize()))
}

fn dir_size_bytes(dir: &Path) -> u64 {
    let mut total: u64 = 0;
    let Ok(entries) = fs::read_dir(dir) else {
        return 0;
    };
    for entry in entries.flatten() {
        let path = entry.path();
        if let Ok(meta) = fs::symlink_metadata(&path) {
            if meta.is_file() {
                total = total.saturating_add(meta.len());
            } else if meta.is_dir() {
                total = total.saturating_add(dir_size_bytes(&path));
            }
        }
    }
    total
}

fn first_child_under(candidate: &str, base_dir: &Path) -> Option<String> {
    let trimmed = candidate.trim();
    if trimmed.is_empty() {
        return None;
    }
    let base = fs::canonicalize(base_dir).unwrap_or_else(|_| base_dir.to_path_buf());
    let cand = fs::canonicalize(Path::new(trimmed)).unwrap_or_else(|_| PathBuf::from(trimmed));
    let rel = cand.strip_prefix(&base).ok()?;
    let first = rel.components().next()?;
    let name = first.as_os_str().to_string_lossy().to_string();
    if name.is_empty() {
        None
    } else {
        Some(name.to_lowercase())
    }
}

fn collect_protected_names(mcp_root: &Path, base_dir: &Path, extra: Option<&Path>) -> HashSet<String> {
    let mut protected = HashSet::new();
    if let Some(p) = extra {
        if let Some(name) = first_child_under(&p.to_string_lossy(), base_dir) {
            protected.insert(name);
        }
    }
    if let Some(reg) = read_json_file(&mcp_root.join("registry.json")) {
        for key in ["gateway_entry", "gateway_python"] {
            if let Some(val) = reg.get(key).and_then(|v| v.as_str()) {
                if let Some(name) = first_child_under(val, base_dir) {
                    protected.insert(name);
                }
            }
        }
        if let Some(projects) = reg.get("projects").and_then(|v| v.as_object()) {
            for proj in projects.values() {
                if let Some(val) = proj.get("release_root").and_then(|v| v.as_str()) {
                    if let Some(name) = first_child_under(val, base_dir) {
                        protected.insert(name);
                    }
                }
            }
        }
    }
    for (fname, fields) in [
        ("shared-context-active.json", &["executable"][..]),
        (
            "shared-context-workbench-active.json",
            &["executable", "source_executable"][..],
        ),
    ] {
        if let Some(data) = read_json_file(&mcp_root.join(fname)) {
            for field in fields {
                if let Some(val) = data.get(*field).and_then(|v| v.as_str()) {
                    if let Some(name) = first_child_under(val, base_dir) {
                        protected.insert(name);
                    }
                }
            }
        }
    }
    protected
}

fn sorted_subdirs_newest_first(dir: &Path) -> Vec<PathBuf> {
    let Ok(entries) = fs::read_dir(dir) else {
        return Vec::new();
    };
    let mut items: Vec<(u128, String, PathBuf)> = entries
        .flatten()
        .filter_map(|e| {
            let path = e.path();
            let meta = fs::symlink_metadata(&path).ok()?;
            if !meta.is_dir() {
                return None;
            }
            let mtime = meta
                .modified()
                .ok()
                .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
                .map(|d| d.as_nanos())
                .unwrap_or(0);
            let name = e.file_name().to_string_lossy().to_string();
            Some((mtime, name, path))
        })
        .collect();
    items.sort_by(|a, b| b.0.cmp(&a.0).then_with(|| b.1.cmp(&a.1)));
    items.into_iter().map(|(_, _, p)| p).collect()
}

fn compute_dir_prune_plan(
    mcp_root: &Path,
    base_dir: &Path,
    extra_keep: Option<&Path>,
    keep_fallback: usize,
) -> (Vec<PathBuf>, Vec<PathBuf>) {
    let protected = collect_protected_names(mcp_root, base_dir, extra_keep);
    let dirs = sorted_subdirs_newest_first(base_dir);
    let mut keep = Vec::new();
    let mut remove = Vec::new();
    let mut fallback_kept = 0usize;
    for dir in dirs {
        let name = dir
            .file_name()
            .map(|n| n.to_string_lossy().to_lowercase())
            .unwrap_or_default();
        if protected.contains(&name) {
            keep.push(dir);
        } else if fallback_kept < keep_fallback {
            fallback_kept += 1;
            keep.push(dir);
        } else {
            remove.push(dir);
        }
    }
    (keep, remove)
}

pub fn get_storage_stats_for(mcp_root: &Path) -> Value {
    let releases_dir = mcp_root.join("releases");
    let client_releases_dir = mcp_root.join("client-releases");
    let staging_dir = mcp_root.join("staging");
    let workbench_dir = mcp_root.join("workbench");

    let (rel_keep, rel_remove) = compute_dir_prune_plan(mcp_root, &releases_dir, None, 1);
    let (cli_keep, cli_remove) = compute_dir_prune_plan(mcp_root, &client_releases_dir, None, 1);

    let releases_bytes = dir_size_bytes(&releases_dir);
    let client_releases_bytes = dir_size_bytes(&client_releases_dir);
    let staging_bytes = dir_size_bytes(&staging_dir);
    let workbench_bytes = dir_size_bytes(&workbench_dir);

    let reclaimable_bytes: u64 = rel_remove
        .iter()
        .chain(cli_remove.iter())
        .map(|p| dir_size_bytes(p))
        .sum::<u64>()
        .saturating_add(staging_bytes);

    json!({
        "mcp_root": mcp_root.display().to_string(),
        "total_bytes": releases_bytes
            .saturating_add(client_releases_bytes)
            .saturating_add(staging_bytes)
            .saturating_add(workbench_bytes),
        "releases_bytes": releases_bytes,
        "client_releases_bytes": client_releases_bytes,
        "workbench_bytes": workbench_bytes,
        "staging_bytes": staging_bytes,
        "release_dirs": rel_keep.len() + rel_remove.len(),
        "client_release_dirs": cli_keep.len() + cli_remove.len(),
        "reclaimable_dirs": rel_remove.len() + cli_remove.len(),
        "reclaimable_bytes": reclaimable_bytes,
    })
}

pub fn get_storage_stats() -> Value {
    let ctx = resolve_runtime();
    get_storage_stats_for(&ctx.mcp_root)
}

pub fn prune_local_releases_with_extra(
    mcp_root: &Path,
    extra_client_dir: Option<&Path>,
    keep_fallback: usize,
) -> Value {
    let releases_dir = mcp_root.join("releases");
    let client_releases_dir = mcp_root.join("client-releases");
    let staging_dir = mcp_root.join("staging");

    let (_, rel_remove) = compute_dir_prune_plan(mcp_root, &releases_dir, None, keep_fallback);
    let (_, cli_remove) =
        compute_dir_prune_plan(mcp_root, &client_releases_dir, extra_client_dir, keep_fallback);

    let mut removed_dirs = 0usize;
    let mut freed_bytes = 0u64;
    for dir in rel_remove.into_iter().chain(cli_remove.into_iter()) {
        let sz = dir_size_bytes(&dir);
        if fs::remove_dir_all(&dir).is_ok() {
            removed_dirs += 1;
            freed_bytes = freed_bytes.saturating_add(sz);
        }
    }

    if let Ok(entries) = fs::read_dir(&staging_dir) {
        let cutoff = SystemTime::now()
            .checked_sub(Duration::from_secs(300))
            .unwrap_or(UNIX_EPOCH);
        for entry in entries.flatten() {
            let path = entry.path();
            let modified = fs::symlink_metadata(&path)
                .and_then(|m| m.modified())
                .unwrap_or(UNIX_EPOCH);
            if modified < cutoff {
                let sz = if path.is_dir() {
                    dir_size_bytes(&path)
                } else {
                    fs::metadata(&path).map(|m| m.len()).unwrap_or(0)
                };
                let ok = if path.is_dir() {
                    fs::remove_dir_all(&path).is_ok()
                } else {
                    fs::remove_file(&path).is_ok()
                };
                if ok {
                    freed_bytes = freed_bytes.saturating_add(sz);
                }
            }
        }
    }

    json!({
        "status": "ok",
        "removed_dirs": removed_dirs,
        "freed_bytes": freed_bytes,
        "storage": get_storage_stats_for(mcp_root),
    })
}

pub fn prune_local_releases() -> Value {
    let ctx = resolve_runtime();
    prune_local_releases_with_extra(&ctx.mcp_root, None, 1)
}

fn resolve_central_connection(ctx: &RuntimeContext) -> Option<(String, String)> {
    if let Some(cfg) = read_json_file(&ctx.home.join("config.json")) {
        let url = cfg
            .get("central")
            .and_then(|c| c.get("url"))
            .and_then(|u| u.as_str())
            .unwrap_or("")
            .trim()
            .trim_end_matches('/')
            .to_string();
        let token = cfg
            .get("central")
            .and_then(|c| c.get("token"))
            .and_then(|t| t.as_str())
            .unwrap_or("")
            .trim()
            .to_string();
        if !url.is_empty() && !token.is_empty() {
            return Some((url, token));
        }
    }
    if let Some(ref bh) = ctx.broker_host {
        if let Some((port, token)) = read_broker_endpoint(bh) {
            return Some((format!("http://127.0.0.1:{port}"), token));
        }
    }
    None
}

fn local_installed_state(ctx: &RuntimeContext) -> Value {
    let stable_wb = ctx
        .mcp_root
        .join("workbench")
        .join("shared-context-workbench.exe");
    let current_exe = env::current_exe().ok();
    let wb_exe = if stable_wb.is_file() {
        Some(stable_wb.clone())
    } else {
        current_exe.clone()
    };
    let wb_sha = wb_exe
        .as_ref()
        .and_then(|p| sha256_file(p).ok())
        .unwrap_or_default();
    let wb_manifest = wb_exe
        .as_ref()
        .and_then(|p| p.parent())
        .and_then(|d| read_json_file(&d.join("workbench-release.json")));
    let wb_version = wb_manifest
        .as_ref()
        .and_then(|m| m.get("version").and_then(|v| v.as_str()))
        .unwrap_or(env!("CARGO_PKG_VERSION"))
        .to_string();
    let raw_wb_build = wb_manifest
        .as_ref()
        .and_then(|m| {
            m.get("feed_build_number")
                .or_else(|| m.get("build_number"))
                .and_then(|v| v.as_u64())
        })
        .unwrap_or(0);
    // Ignore 19-digit Unix nanosecond timestamps from Unity bootstrap manifests
    let wb_build = if raw_wb_build > 0 && raw_wb_build < 1_000_000 {
        raw_wb_build
    } else {
        read_json_file(&ctx.mcp_root.join("shared-context-workbench-active.json"))
            .and_then(|a| a.get("feed_build_number").and_then(|v| v.as_u64()))
            .filter(|&n| n > 0 && n < 1_000_000)
            .unwrap_or(0)
    };
    let wb_release_id = wb_manifest
        .as_ref()
        .and_then(|m| m.get("release_id").and_then(|v| v.as_str()))
        .unwrap_or("")
        .to_string();

    let active_cli = read_json_file(&ctx.mcp_root.join("shared-context-active.json"));
    let cli_exe = active_cli
        .as_ref()
        .and_then(|a| a.get("executable").and_then(|v| v.as_str()))
        .map(PathBuf::from)
        .filter(|p| p.is_file());
    let cli_manifest = cli_exe
        .as_ref()
        .and_then(|p| p.parent())
        .and_then(|d| read_json_file(&d.join("client-release.json")));
    let cli_release_id = cli_manifest
        .as_ref()
        .and_then(|m| m.get("release_id").and_then(|v| v.as_str()))
        .or_else(|| {
            active_cli
                .as_ref()
                .and_then(|a| a.get("release_id").and_then(|v| v.as_str()))
        })
        .unwrap_or("")
        .to_string();
    let cli_version = cli_manifest
        .as_ref()
        .and_then(|m| m.get("version").and_then(|v| v.as_str()))
        .unwrap_or("")
        .to_string();
    let cli_build = active_cli
        .as_ref()
        .and_then(|a| a.get("feed_build_number").and_then(|v| v.as_u64()))
        .unwrap_or(0);

    json!({
        "workbench_exe": wb_exe.map(|p| p.display().to_string()).unwrap_or_default(),
        "workbench_sha256": wb_sha,
        "workbench_version": wb_version,
        "workbench_build_number": wb_build,
        "workbench_release_id": wb_release_id,
        "workbench_using_fixed_path": stable_wb.is_file(),
        "client_installed": cli_exe.is_some(),
        "client_exe": cli_exe.map(|p| p.display().to_string()).unwrap_or_default(),
        "client_version": cli_version,
        "client_release_id": cli_release_id,
        "client_build_number": cli_build,
    })
}

pub async fn check_for_updates() -> Value {
    let ctx = resolve_runtime();
    let local = local_installed_state(&ctx);
    let storage = get_storage_stats_for(&ctx.mcp_root);
    let auto_update = services::read_auto_update(&ctx);
    let Some((central_url, token)) = resolve_central_connection(&ctx) else {
        return json!({
            "status": "not_configured",
            "update_available": false,
            "auto_update": auto_update,
            "reason": "central_not_configured",
            "local": local,
            "storage": storage,
        });
    };

    let client = match reqwest::Client::builder()
        .timeout(Duration::from_secs(6))
        .build()
    {
        Ok(c) => c,
        Err(e) => {
            return json!({
                "status": "error",
                "update_available": false,
                "reason": format!("http_client_error: {e}"),
                "local": local,
                "storage": storage,
            });
        }
    };

    let url = format!("{central_url}/releases/latest");
    let primary_resp = client
        .get(&url)
        .header("Authorization", format!("Bearer {token}"))
        .send()
        .await;
    let resp = match primary_resp {
        Ok(r) => {
            if let (Some((host, _)), Some(remote)) =
                (parse_cacheable_host_port(&central_url), r.remote_addr())
            {
                write_dns_fallback_ip(&ctx.home, &host, remote.ip());
            }
            r
        }
        Err(primary_err) => {
            let mut fallback_result: Option<Result<reqwest::Response, reqwest::Error>> = None;
            if let Some((host, port)) = parse_cacheable_host_port(&central_url) {
                if let Some(cached_ip) = read_dns_fallback_ip(&ctx.home, &host) {
                    if let Ok(fb_client) = reqwest::Client::builder()
                        .timeout(Duration::from_secs(6))
                        .resolve(&host, SocketAddr::new(cached_ip, port))
                        .build()
                    {
                        fallback_result = Some(
                            fb_client
                                .get(&url)
                                .header("Authorization", format!("Bearer {token}"))
                                .send()
                                .await,
                        );
                    }
                }
            }
            match fallback_result {
                Some(Ok(r)) => r,
                _ => {
                    return json!({
                        "status": "unreachable",
                        "update_available": false,
                        "reason": format!("central_unreachable: {primary_err}"),
                        "local": local,
                        "storage": storage,
                    });
                }
            }
        }
    };

    if !resp.status().is_success() {
        return json!({
            "status": "error",
            "update_available": false,
            "reason": format!("http_status_{}", resp.status().as_u16()),
            "local": local,
            "storage": storage,
        });
    }

    let body: Value = match resp.json().await {
        Ok(v) => v,
        Err(e) => {
            return json!({
                "status": "error",
                "update_available": false,
                "reason": format!("invalid_json: {e}"),
                "local": local,
                "storage": storage,
            });
        }
    };

    if body.get("available").and_then(|v| v.as_bool()) != Some(true) {
        return json!({
            "status": "no_release",
            "update_available": false,
            "local": local,
            "storage": storage,
        });
    }

    let Some(release) = body.get("release").and_then(|v| v.as_object()) else {
        return json!({
            "status": "no_release",
            "update_available": false,
            "local": local,
            "storage": storage,
        });
    };

    let artifacts = release.get("artifacts").and_then(|v| v.as_object());
    let remote_wb = artifacts.and_then(|a| a.get("workbench")).and_then(|v| v.as_object());
    let remote_cli = artifacts.and_then(|a| a.get("client")).and_then(|v| v.as_object());

    let local_wb_sha = local["workbench_sha256"].as_str().unwrap_or("").to_lowercase();
    let local_wb_fixed = local["workbench_using_fixed_path"].as_bool().unwrap_or(false);
    let remote_wb_sha = remote_wb
        .and_then(|w| w.get("sha256").and_then(|v| v.as_str()))
        .unwrap_or("")
        .to_lowercase();
    let wb_needs_update = !remote_wb_sha.is_empty() && (!local_wb_fixed || remote_wb_sha != local_wb_sha);

    let local_cli_installed = local["client_installed"].as_bool().unwrap_or(false);
    let local_cli_rel = local["client_release_id"].as_str().unwrap_or("");
    let remote_cli_rel = remote_cli
        .and_then(|c| c.get("release_id").and_then(|v| v.as_str()))
        .unwrap_or("");
    let remote_cli_sha = remote_cli
        .and_then(|c| c.get("sha256").and_then(|v| v.as_str()))
        .unwrap_or("");
    let cli_needs_update = local_cli_installed
        && !remote_cli_sha.is_empty()
        && ((!remote_cli_rel.is_empty() && remote_cli_rel != local_cli_rel)
            || (remote_cli_rel.is_empty()
                && release.get("build_number").and_then(|v| v.as_u64()).unwrap_or(0)
                    > local["client_build_number"].as_u64().unwrap_or(0)));

    let mut download_bytes: u64 = 0;
    if wb_needs_update {
        download_bytes = download_bytes.saturating_add(
            remote_wb
                .and_then(|w| w.get("size_bytes").and_then(|v| v.as_u64()))
                .unwrap_or(0),
        );
    }
    if cli_needs_update {
        download_bytes = download_bytes.saturating_add(
            remote_cli
                .and_then(|c| c.get("size_bytes").and_then(|v| v.as_u64()))
                .unwrap_or(0),
        );
    }

    // When local hashes match the Central feed, infer sequential Build # cleanly
    let remote_build = release
        .get("build_number")
        .and_then(|v| v.as_u64())
        .unwrap_or(0);
    let mut local_enriched = local;
    if let Some(obj) = local_enriched.as_object_mut() {
        if !wb_needs_update && remote_build > 0 && obj["workbench_build_number"].as_u64().unwrap_or(0) == 0 {
            obj.insert("workbench_build_number".into(), json!(remote_build));
        }
        if !cli_needs_update
            && local_cli_installed
            && remote_build > 0
            && obj["client_build_number"].as_u64().unwrap_or(0) == 0
        {
            obj.insert("client_build_number".into(), json!(remote_build));
        }
    }

    let auto_update = services::read_auto_update(&ctx);
    let update_available = wb_needs_update || cli_needs_update;
    let mut result = json!({
        "status": "ok",
        "update_available": update_available,
        "workbench_needs_update": wb_needs_update,
        "client_needs_update": cli_needs_update,
        "download_bytes": download_bytes,
        "auto_update": auto_update,
        "local": local_enriched,
        "remote": release,
        "storage": storage,
    });
    if !update_available {
        record_auto_update_synced(&ctx.mcp_root, remote_build);
        if let Some(obj) = result.as_object_mut() {
            obj.insert("auto_update_paused".into(), json!(false));
        }
    } else {
        let key = attempt_key_from_check(&result);
        let (paused, _cooldown) = is_loop_guard_tripped(&ctx.mcp_root, &key);
        if let Some(obj) = result.as_object_mut() {
            obj.insert("auto_update_paused".into(), json!(paused));
        }
    }
    result
}

fn emit_progress(app: &AppHandle, stage: &str, message: &str, percent: u8) {
    let _ = app.emit(
        "update-progress",
        json!({
            "stage": stage,
            "message": message,
            "percent": percent,
        }),
    );
}

async fn download_and_verify(
    client: &reqwest::Client,
    url: &str,
    token: &str,
    dest: &Path,
    expected_sha256: &str,
    expected_size: u64,
    app: &AppHandle,
    stage: &str,
    label: &str,
    pct_start: u8,
    pct_end: u8,
) -> Result<(), String> {
    if let Some(parent) = dest.parent() {
        fs::create_dir_all(parent).map_err(|e| format!("mkdir_failed: {e}"))?;
    }
    let resp = client
        .get(url)
        .header("Authorization", format!("Bearer {token}"))
        .send()
        .await
        .map_err(|e| format!("download_request_failed: {e}"))?;
    if !resp.status().is_success() {
        return Err(format!("download_http_{}", resp.status().as_u16()));
    }
    let total = resp.content_length().unwrap_or(expected_size).max(1);
    let mut file = File::create(dest).map_err(|e| format!("create_file_failed: {e}"))?;
    let mut hasher = Sha256::new();
    let mut received: u64 = 0;
    let mut last_pct = pct_start;
    let mut stream = resp.bytes_stream();
    while let Some(chunk) = stream.next().await {
        let bytes = chunk.map_err(|e| format!("download_stream_failed: {e}"))?;
        file.write_all(&bytes)
            .map_err(|e| format!("write_failed: {e}"))?;
        hasher.update(&bytes);
        received = received.saturating_add(bytes.len() as u64);
        let span = pct_end.saturating_sub(pct_start) as u64;
        let pct = pct_start.saturating_add(((received.min(total) * span) / total) as u8);
        if pct > last_pct {
            last_pct = pct;
            emit_progress(app, stage, label, pct);
        }
    }
    file.flush().map_err(|e| format!("flush_failed: {e}"))?;
    drop(file);

    let actual_sha = hex::encode(hasher.finalize());
    if !actual_sha.eq_ignore_ascii_case(expected_sha256) {
        let _ = fs::remove_file(dest);
        return Err(format!(
            "sha256_mismatch: expected={expected_sha256} actual={actual_sha}"
        ));
    }
    Ok(())
}

#[cfg(target_os = "windows")]
fn extract_zip_safely(zip_path: &Path, dest_dir: &Path) -> Result<(), String> {
    fs::create_dir_all(dest_dir).map_err(|e| format!("mkdir_extract_failed: {e}"))?;
    let zip_esc = zip_path.display().to_string().replace('\'', "''");
    let dest_esc = dest_dir.display().to_string().replace('\'', "''");
    let ps = format!(
        "Add-Type -AssemblyName System.IO.Compression.FileSystem; \
         $dest = [System.IO.Path]::GetFullPath('{dest_esc}'); \
         if (-not $dest.EndsWith([System.IO.Path]::DirectorySeparatorChar)) {{ $dest += [System.IO.Path]::DirectorySeparatorChar }}; \
         $zip = [System.IO.Compression.ZipFile]::OpenRead('{zip_esc}'); \
         try {{ \
           foreach ($entry in $zip.Entries) {{ \
             $target = [System.IO.Path]::GetFullPath((Join-Path $dest $entry.FullName)); \
             if (-not $target.StartsWith($dest, [System.StringComparison]::OrdinalIgnoreCase)) {{ throw 'zip_path_traversal' }}; \
             if ([string]::IsNullOrEmpty($entry.Name)) {{ [void][System.IO.Directory]::CreateDirectory($target); continue }}; \
             [void][System.IO.Directory]::CreateDirectory([System.IO.Path]::GetDirectoryName($target)); \
             [System.IO.Compression.ZipFileExtensions]::ExtractToFile($entry, $target, $true); \
           }} \
         }} finally {{ $zip.Dispose() }}"
    );
    let utf16: Vec<u8> = ps.encode_utf16().flat_map(|u| u.to_le_bytes()).collect();
    let encoded = base64::engine::general_purpose::STANDARD.encode(&utf16);
    let mut cmd = Command::new("powershell.exe");
    cmd.creation_flags(CREATE_NO_WINDOW);
    let out = cmd
        .args(["-NoProfile", "-NonInteractive", "-EncodedCommand", &encoded])
        .output()
        .map_err(|e| format!("extract_spawn_failed: {e}"))?;
    if !out.status.success() {
        return Err(format!(
            "extract_failed: {}",
            String::from_utf8_lossy(&out.stderr).trim()
        ));
    }
    Ok(())
}

#[cfg(not(target_os = "windows"))]
fn extract_zip_safely(_zip_path: &Path, _dest_dir: &Path) -> Result<(), String> {
    Err("hot_update_windows_only".into())
}

#[cfg(target_os = "windows")]
fn swap_and_relaunch_workbench(
    current_pid: u32,
    new_exe: &Path,
    target_exe: &Path,
    mcp_root: &Path,
    build_number: u64,
    release_id: &str,
    start_hidden: bool,
) -> Result<(), String> {
    let stable_dir = target_exe
        .parent()
        .ok_or_else(|| "invalid_workbench_target_dir".to_string())?;
    let old_exe = stable_dir.join("shared-context-workbench.old.exe");
    if old_exe.is_file() {
        let _ = fs::remove_file(&old_exe);
    }

    // Windows NTFS allows renaming a currently running .exe image while preventing delete/overwrite.
    let mut backed_up_old = false;
    if target_exe.is_file() {
        fs::rename(target_exe, &old_exe).map_err(|e| format!("rename_running_exe_failed: {e}"))?;
        backed_up_old = true;
    }
    if let Err(err) = fs::rename(new_exe, target_exe) {
        if backed_up_old {
            let _ = fs::rename(&old_exe, target_exe);
        }
        return Err(format!("activate_new_exe_failed: {err}"));
    }

    let active_path = mcp_root.join("shared-context-workbench-active.json");
    let mut active_obj = read_json_file(&active_path)
        .and_then(|v| v.as_object().cloned())
        .unwrap_or_default();
    active_obj.insert("schema".into(), json!("qz_shared_context_workbench_active.v1"));
    active_obj.insert("executable".into(), json!(target_exe.display().to_string()));
    active_obj.insert("feed_build_number".into(), json!(build_number));
    active_obj.insert("release_id".into(), json!(release_id));
    active_obj.insert("updated_at_epoch".into(), json!(now_unix_secs()));
    let _ = write_json_atomic(&active_path, &Value::Object(active_obj));

    // Spawn the newly activated workbench binary directly; it waits for current_pid
    // before initializing Tauri single-instance and deletes shared-context-workbench.old.exe.
    let mut cmd = Command::new(target_exe);
    cmd.arg("--wait-pid").arg(current_pid.to_string());
    if let Ok(guard) = crate::initial_unity_project_slot().lock() {
        if let Some(ref project_path) = *guard {
            if !project_path.trim().is_empty() {
                cmd.arg("--unity-project").arg(project_path);
            }
        }
    }
    if start_hidden {
        cmd.arg("--start-hidden");
    }
    cmd.current_dir(stable_dir)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .creation_flags(CREATE_NEW_PROCESS_GROUP);
    cmd.spawn()
        .map_err(|e| format!("relaunch_workbench_failed: {e}"))?;
    Ok(())
}

#[cfg(not(target_os = "windows"))]
fn swap_and_relaunch_workbench(
    _current_pid: u32,
    _new_exe: &Path,
    _target_exe: &Path,
    _mcp_root: &Path,
    _build_number: u64,
    _release_id: &str,
    _start_hidden: bool,
) -> Result<(), String> {
    Err("hot_update_windows_only".into())
}

pub async fn apply_hot_update(app: AppHandle) -> Result<Value, String> {
    reset_auto_update_loop_guard();
    apply_hot_update_inner(app, false).await
}

async fn apply_hot_update_inner(app: AppHandle, auto_mode: bool) -> Result<Value, String> {
    let Some(_mem_guard) = UpdateProgressGuard::try_acquire() else {
        return Ok(json!({ "status": "already_updating", "message": "已有更新任务正在进行中" }));
    };
    let ctx = resolve_runtime();
    let Some(_file_lock) = HotUpdateFileLock::try_acquire(&ctx.mcp_root) else {
        return Ok(json!({ "status": "already_updating", "message": "另一进程正在执行热更" }));
    };

    emit_progress(&app, "checking", "正在核对中央服最新版本…", 5);
    let check = check_for_updates().await;
    if check.get("status").and_then(|v| v.as_str()) != Some("ok") {
        return Err(check
            .get("reason")
            .and_then(|v| v.as_str())
            .unwrap_or("update_check_failed")
            .to_string());
    }
    if check.get("update_available").and_then(|v| v.as_bool()) != Some(true) {
        return Ok(json!({ "status": "up_to_date", "message": "当前已是最新版本" }));
    }

    let attempt_key = attempt_key_from_check(&check);
    if auto_mode {
        let (paused, in_cooldown) = is_loop_guard_tripped(&ctx.mcp_root, &attempt_key);
        if paused {
            let _ = app.emit(
                "auto-update-event",
                json!({
                    "status": "paused_loop_guard",
                    "build_number": check["remote"]["build_number"],
                }),
            );
            return Ok(json!({ "status": "skipped_loop_guard" }));
        }
        if in_cooldown {
            return Ok(json!({ "status": "skipped_cooldown" }));
        }
        record_auto_update_attempt(&ctx.mcp_root, &attempt_key);
        let _ = app.emit(
            "auto-update-event",
            json!({
                "status": "started",
                "build_number": check["remote"]["build_number"],
                "workbench_needs_update": check["workbench_needs_update"],
                "client_needs_update": check["client_needs_update"],
            }),
        );
    }
    let (central_url, token) =
        resolve_central_connection(&ctx).ok_or_else(|| "central_not_configured".to_string())?;
    let remote = check
        .get("remote")
        .and_then(|v| v.as_object())
        .ok_or_else(|| "remote_manifest_missing".to_string())?;
    let build_number = remote
        .get("build_number")
        .and_then(|v| v.as_u64())
        .unwrap_or(0);
    let version = remote
        .get("version")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .to_string();
    let wb_needs = check["workbench_needs_update"].as_bool().unwrap_or(false);
    let cli_needs = check["client_needs_update"].as_bool().unwrap_or(false);

    let http_client = build_central_http_client_with_fallback(
        &ctx.home,
        &central_url,
        Duration::from_secs(180),
    )
    .await?;

    let mut client_updated = false;
    let mut new_client_dir: Option<PathBuf> = None;

    if cli_needs {
        let cli_art = remote
            .get("artifacts")
            .and_then(|a| a.get("client"))
            .and_then(|v| v.as_object())
            .ok_or_else(|| "client_artifact_missing".to_string())?;
        let dl_path = cli_art
            .get("download_path")
            .and_then(|v| v.as_str())
            .ok_or_else(|| "client_download_path_missing".to_string())?;
        let expected_sha = cli_art
            .get("sha256")
            .and_then(|v| v.as_str())
            .ok_or_else(|| "client_sha256_missing".to_string())?;
        let size_bytes = cli_art
            .get("size_bytes")
            .and_then(|v| v.as_u64())
            .unwrap_or(0);
        let release_id = cli_art
            .get("release_id")
            .and_then(|v| v.as_str())
            .unwrap_or("");

        let stamp = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_millis())
            .unwrap_or(0);
        let staging_zip = ctx
            .mcp_root
            .join("staging")
            .join(format!("client-b{build_number}-{stamp}.zip"));
        emit_progress(&app, "downloading_client", "正在从中央服下载新版客户端…", 12);
        download_and_verify(
            &http_client,
            &format!("{central_url}{dl_path}"),
            &token,
            &staging_zip,
            expected_sha,
            size_bytes,
            &app,
            "downloading_client",
            "正在从中央服下载新版客户端…",
            12,
            45,
        )
        .await?;

        emit_progress(&app, "extracting_client", "正在校验并解压新版客户端…", 50);
        let sha_prefix: String = expected_sha.chars().take(8).collect();
        let target_dir = ctx
            .mcp_root
            .join("client-releases")
            .join(format!("b{build_number}-{sha_prefix}"));
        let extract_tmp = ctx
            .mcp_root
            .join("staging")
            .join(format!("client-extract-{stamp}"));

        let zip_clone = staging_zip.clone();
        let extract_clone = extract_tmp.clone();
        let extract_res =
            tokio::task::spawn_blocking(move || extract_zip_safely(&zip_clone, &extract_clone))
                .await
                .map_err(|e| format!("extract_join_failed: {e}"))?;
        let _ = fs::remove_file(&staging_zip);
        if let Err(err) = extract_res {
            let _ = fs::remove_dir_all(&extract_tmp);
            return Err(err);
        }

        let extracted_exe = extract_tmp.join("shared-context-client.exe");
        if !extracted_exe.is_file() {
            let _ = fs::remove_dir_all(&extract_tmp);
            return Err("client_archive_missing_executable".into());
        }

        if let Some(parent) = target_dir.parent() {
            fs::create_dir_all(parent).map_err(|e| format!("mkdir_client_releases_failed: {e}"))?;
        }
        if target_dir.exists() {
            let _ = fs::remove_dir_all(&target_dir);
        }
        fs::rename(&extract_tmp, &target_dir).map_err(|e| {
            let _ = fs::remove_dir_all(&extract_tmp);
            format!("move_client_release_failed: {e}")
        })?;

        let final_exe = target_dir.join("shared-context-client.exe");
        let extracted_manifest = read_json_file(&target_dir.join("client-release.json"));
        let final_rel_id = extracted_manifest
            .as_ref()
            .and_then(|m| m.get("release_id").and_then(|v| v.as_str()))
            .unwrap_or(release_id)
            .to_string();
        let final_build_num = extracted_manifest
            .as_ref()
            .and_then(|m| m.get("build_number").and_then(|v| v.as_u64()))
            .unwrap_or(build_number);

        emit_progress(&app, "restarting_sidecar", "正在平滑切换并重启本机 Sidecar…", 65);
        let _ = services::control_service("sidecar", "stop").await;

        let active_path = ctx.mcp_root.join("shared-context-active.json");
        let mut active_obj = read_json_file(&active_path)
            .and_then(|v| v.as_object().cloned())
            .unwrap_or_default();
        active_obj.insert("executable".into(), json!(final_exe.display().to_string()));
        if !final_rel_id.is_empty() {
            active_obj.insert("release_id".into(), json!(final_rel_id));
        }
        active_obj.insert("build_number".into(), json!(final_build_num));
        active_obj.insert("feed_build_number".into(), json!(build_number));
        write_json_atomic(&active_path, &Value::Object(active_obj))?;

        let _ = services::control_service("sidecar", "start").await;
        client_updated = true;
        new_client_dir = Some(target_dir);
    }

    emit_progress(&app, "pruning", "正在清理旧版本缓存目录…", 75);
    let root_for_prune = ctx.mcp_root.clone();
    let keep_cli = new_client_dir.clone();
    let _ = tokio::task::spawn_blocking(move || {
        prune_local_releases_with_extra(&root_for_prune, keep_cli.as_deref(), 1)
    })
    .await;

    if wb_needs {
        let wb_art = remote
            .get("artifacts")
            .and_then(|a| a.get("workbench"))
            .and_then(|v| v.as_object())
            .ok_or_else(|| "workbench_artifact_missing".to_string())?;
        let dl_path = wb_art
            .get("download_path")
            .and_then(|v| v.as_str())
            .ok_or_else(|| "workbench_download_path_missing".to_string())?;
        let expected_sha = wb_art
            .get("sha256")
            .and_then(|v| v.as_str())
            .ok_or_else(|| "workbench_sha256_missing".to_string())?;
        let size_bytes = wb_art
            .get("size_bytes")
            .and_then(|v| v.as_u64())
            .unwrap_or(0);
        let release_id = wb_art
            .get("release_id")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string();

        let stable_dir = ctx.mcp_root.join("workbench");
        fs::create_dir_all(&stable_dir).map_err(|e| format!("mkdir_workbench_failed: {e}"))?;
        let target_exe = stable_dir.join("shared-context-workbench.exe");
        let new_exe = stable_dir.join("shared-context-workbench.new.exe");

        emit_progress(&app, "downloading_workbench", "正在下载新版桌面工作台…", 80);
        download_and_verify(
            &http_client,
            &format!("{central_url}{dl_path}"),
            &token,
            &new_exe,
            expected_sha,
            size_bytes,
            &app,
            "downloading_workbench",
            "正在下载新版桌面工作台…",
            80,
            92,
        )
        .await?;

        let _ = write_json_atomic(
            &stable_dir.join("workbench-release.json"),
            &json!({
                "schema": "shared_context_workbench_release.v1",
                "version": version,
                "build_number": build_number,
                "feed_build_number": build_number,
                "release_id": release_id,
                "sha256": expected_sha,
                "platform": "win-x64",
                "executable": "shared-context-workbench.exe",
            }),
        );

        let start_hidden = auto_mode
            && !app
                .get_webview_window("main")
                .and_then(|w| w.is_visible().ok())
                .unwrap_or(true);

        emit_progress(&app, "relaunching", "校验通过，正在切换并重启工作台…", 96);
        if auto_mode {
            let _ = app.emit(
                "auto-update-event",
                json!({
                    "status": "relaunching",
                    "build_number": build_number,
                    "version": version,
                    "workbench_updated": true,
                    "client_updated": client_updated,
                }),
            );
        }
        swap_and_relaunch_workbench(
            std::process::id(),
            &new_exe,
            &target_exe,
            &ctx.mcp_root,
            build_number,
            &release_id,
            start_hidden,
        )?;

        let app_exit = app.clone();
        tauri::async_runtime::spawn(async move {
            tokio::time::sleep(Duration::from_millis(250)).await;
            crate::APP_EXITING.store(true, Ordering::SeqCst);
            app_exit.exit(0);
        });

        return Ok(json!({
            "status": "relaunching",
            "workbench_updated": true,
            "client_updated": client_updated,
            "build_number": build_number,
            "version": version,
        }));
    }

    record_auto_update_synced(&ctx.mcp_root, build_number);
    emit_progress(&app, "done", "热更完成！", 100);
    if auto_mode {
        let _ = app.emit(
            "auto-update-event",
            json!({
                "status": "updated",
                "build_number": build_number,
                "version": version,
                "workbench_updated": false,
                "client_updated": client_updated,
            }),
        );
    }
    Ok(json!({
        "status": "ok",
        "workbench_updated": false,
        "client_updated": client_updated,
        "build_number": build_number,
        "version": version,
    }))
}

pub fn spawn_auto_update_loop(app: AppHandle) {
    #[cfg(not(target_os = "windows"))]
    {
        let _ = app;
        return;
    }
    #[cfg(target_os = "windows")]
    tauri::async_runtime::spawn(async move {
        tokio::time::sleep(Duration::from_secs(AUTO_UPDATE_STARTUP_DELAY_SECS)).await;
        loop {
            if crate::APP_EXITING.load(Ordering::SeqCst) {
                break;
            }
            let ctx = resolve_runtime();
            if services::read_auto_update(&ctx) && !UPDATE_IN_PROGRESS.load(Ordering::SeqCst) {
                let check = check_for_updates().await;
                if check.get("status").and_then(|v| v.as_str()) == Some("ok")
                    && check.get("update_available").and_then(|v| v.as_bool()) == Some(true)
                {
                    if let Err(err) = apply_hot_update_inner(app.clone(), true).await {
                        record_auto_update_error(&ctx.mcp_root, &err);
                        let _ = app.emit(
                            "auto-update-event",
                            json!({
                                "status": "error",
                                "reason": err,
                            }),
                        );
                    }
                }
            }
            tokio::time::sleep(Duration::from_secs(AUTO_UPDATE_POLL_INTERVAL_SECS)).await;
        }
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn dns_fallback_parses_host_and_skips_literals() {
        assert_eq!(
            parse_cacheable_host_port("http://GIH-D-27606.game.ntes:8766"),
            Some(("gih-d-27606.game.ntes".to_string(), 8766))
        );
        assert_eq!(
            parse_cacheable_host_port("https://broker.example.local/api"),
            Some(("broker.example.local".to_string(), 443))
        );
        assert_eq!(parse_cacheable_host_port("http://10.226.101.170:8766"), None);
        assert_eq!(parse_cacheable_host_port("http://127.0.0.1:8766"), None);
        assert_eq!(parse_cacheable_host_port("http://localhost:8766"), None);
        assert_eq!(parse_cacheable_host_port("http://[::1]:8766"), None);
    }

    #[test]
    fn dns_fallback_round_trips_shared_json_cache() {
        let dir = env::temp_dir().join(format!(
            "sc_dns_fb_test_{}",
            SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .map(|d| d.as_nanos())
                .unwrap_or(0)
        ));
        let _ = fs::create_dir_all(&dir);
        let ip: IpAddr = "10.226.101.170".parse().unwrap();
        write_dns_fallback_ip(&dir, "gih-d-27606.game.ntes", ip);
        assert_eq!(
            read_dns_fallback_ip(&dir, "gih-d-27606.game.ntes"),
            Some(ip)
        );
        let _ = fs::remove_dir_all(&dir);
    }
}
