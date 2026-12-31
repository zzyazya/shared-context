use crate::notifier;
use crate::runtime::{read_sidecar_endpoint, resolve_runtime};
use base64::Engine as _;
use futures_util::StreamExt;
use serde_json::{json, Value};
use std::sync::OnceLock;
use std::time::Duration;
use tauri::{AppHandle, Emitter};

fn shared_http_client() -> Result<&'static reqwest::Client, String> {
    static CLIENT: OnceLock<reqwest::Client> = OnceLock::new();
    if let Some(c) = CLIENT.get() {
        return Ok(c);
    }
    let built = reqwest::Client::builder()
        .timeout(Duration::from_secs(35))
        .pool_max_idle_per_host(8)
        .pool_idle_timeout(Duration::from_secs(60))
        .no_proxy()
        .build()
        .map_err(|e| format!("HTTP_CLIENT_ERROR: {e}"))?;
    Ok(CLIENT.get_or_init(|| built))
}

pub async fn sidecar_request(
    method: &str,
    path: &str,
    body: Option<Value>,
) -> Result<Value, String> {
    let ctx = resolve_runtime();
    let (port, token) =
        read_sidecar_endpoint(&ctx).ok_or_else(|| "SIDECAR_OFFLINE: 本机 Sidecar 服务未运行".to_string())?;
    let clean_path = if path.starts_with('/') {
        path.to_string()
    } else {
        format!("/{path}")
    };
    let url = format!("http://127.0.0.1:{port}{clean_path}");
    let client = shared_http_client()?;

    let req = match method.trim().to_uppercase().as_str() {
        "GET" => client.get(&url),
        "POST" => client.post(&url).json(&body.unwrap_or_else(|| json!({}))),
        other => return Err(format!("UNSUPPORTED_METHOD: {other}")),
    };
    let resp = req
        .header("Authorization", format!("Bearer {token}"))
        .send()
        .await
        .map_err(|e| format!("SIDECAR_UNREACHABLE: {e}"))?;

    let status_code = resp.status();
    let text = resp.text().await.map_err(|e| format!("READ_BODY_ERROR: {e}"))?;
    let parsed: Value = serde_json::from_str(&text)
        .unwrap_or_else(|_| json!({ "status": "error", "http_status": status_code.as_u16(), "raw": text }));
    if !status_code.is_success() {
        let msg = parsed
            .get("error")
            .or_else(|| parsed.get("reason"))
            .and_then(|v| v.as_str())
            .unwrap_or("request_failed");
        return Err(format!("HTTP_{}: {msg}", status_code.as_u16()));
    }
    Ok(parsed)
}

pub async fn sidecar_media_data_url(handoff_id: &str, media_id: &str) -> Result<Value, String> {
    let ctx = resolve_runtime();
    let (port, token) =
        read_sidecar_endpoint(&ctx).ok_or_else(|| "SIDECAR_OFFLINE".to_string())?;
    let url = format!(
        "http://127.0.0.1:{port}/desktop/team/handoff/media?handoff_id={}&media_id={}",
        encode_query_component(handoff_id),
        encode_query_component(media_id),
    );
    let client = shared_http_client()?;
    let resp = client
        .get(&url)
        .header("Authorization", format!("Bearer {token}"))
        .send()
        .await
        .map_err(|e| e.to_string())?;
    if !resp.status().is_success() {
        return Err(format!("media_http_{}", resp.status().as_u16()));
    }
    let mime = resp
        .headers()
        .get(reqwest::header::CONTENT_TYPE)
        .and_then(|v| v.to_str().ok())
        .unwrap_or("application/octet-stream")
        .to_string();
    let bytes = resp.bytes().await.map_err(|e| e.to_string())?;
    if bytes.len() > 24 * 1024 * 1024 {
        return Err("media_too_large_for_inline_preview".into());
    }
    let b64 = base64::engine::general_purpose::STANDARD.encode(&bytes);
    Ok(json!({
        "status": "ok",
        "mime": mime,
        "size_bytes": bytes.len(),
        "data_url": format!("data:{mime};base64,{b64}"),
    }))
}

fn encode_query_component(input: &str) -> String {
    let mut out = String::with_capacity(input.len());
    for byte in input.as_bytes() {
        match byte {
            b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' | b'-' | b'_' | b'.' | b'~' => {
                out.push(*byte as char);
            }
            _ => {
                out.push_str(&format!("%{:02X}", byte));
            }
        }
    }
    out
}

pub fn spawn_sse_bridge(app: AppHandle) {
    tauri::async_runtime::spawn(async move {
        let client = match reqwest::Client::builder().no_proxy().build() {
            Ok(c) => c,
            Err(_) => return,
        };
        let mut was_connected = false;
        loop {
            let ctx = resolve_runtime();
            let Some((port, token)) = read_sidecar_endpoint(&ctx) else {
                if was_connected {
                    was_connected = false;
                    let _ = app.emit("sidecar-connection", json!({ "connected": false }));
                }
                tokio::time::sleep(Duration::from_secs(2)).await;
                continue;
            };
            let url = format!("http://127.0.0.1:{port}/desktop/events");
            let resp = client
                .get(&url)
                .header("Authorization", format!("Bearer {token}"))
                .header("Accept", "text/event-stream")
                .send()
                .await;
            let Ok(response) = resp else {
                if was_connected {
                    was_connected = false;
                    let _ = app.emit("sidecar-connection", json!({ "connected": false }));
                }
                tokio::time::sleep(Duration::from_secs(2)).await;
                continue;
            };
            if !response.status().is_success() {
                tokio::time::sleep(Duration::from_secs(2)).await;
                continue;
            }
            was_connected = true;
            let _ = app.emit("sidecar-connection", json!({ "connected": true, "port": port }));

            let mut stream = response.bytes_stream();
            let mut buffer = String::new();
            let mut current_event = String::from("message");
            let mut data_lines: Vec<String> = Vec::new();

            while let Some(chunk_res) = stream.next().await {
                let Ok(chunk) = chunk_res else {
                    break;
                };
                buffer.push_str(&String::from_utf8_lossy(&chunk));
                while let Some(pos) = buffer.find('\n') {
                    let line = buffer[..pos].trim_end_matches('\r').to_string();
                    buffer.drain(..=pos);
                    if line.is_empty() {
                        if !data_lines.is_empty() {
                            let raw_data = data_lines.join("\n");
                            let parsed: Value = serde_json::from_str(&raw_data)
                                .unwrap_or_else(|_| json!({ "raw": raw_data }));
                            let ev_name = current_event.clone();
                            let _ = app.emit(
                                "sidecar-event",
                                json!({ "event": ev_name, "data": parsed }),
                            );
                            if ev_name == "notification" {
                                notifier::handle_sse_notification(&app, &parsed);
                            }
                            data_lines.clear();
                        }
                        current_event = String::from("message");
                        continue;
                    }
                    if line.starts_with(':') {
                        continue;
                    }
                    if let Some(ev) = line.strip_prefix("event:") {
                        current_event = ev.trim().to_string();
                    } else if let Some(d) = line.strip_prefix("data:") {
                        data_lines.push(d.trim_start().to_string());
                    }
                }
            }
            if was_connected {
                was_connected = false;
                let _ = app.emit("sidecar-connection", json!({ "connected": false }));
            }
            tokio::time::sleep(Duration::from_secs(2)).await;
        }
    });
}


