use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::env;
use std::fs;
use std::path::{Path, PathBuf};

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ClientCommand {
    pub program: PathBuf,
    pub prefix_args: Vec<String>,
    pub python_path: Option<PathBuf>,
    pub is_frozen: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct BrokerHostRegistration {
    pub registration_path: PathBuf,
    pub python: PathBuf,
    pub source_root: PathBuf,
    pub home: PathBuf,
    pub team_home: PathBuf,
    pub bind_host: String,
    pub central_url: String,
    pub port: u16,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RuntimeContext {
    pub mcp_root: PathBuf,
    pub home: PathBuf,
    pub team_home: PathBuf,
    pub client_cmd: Option<ClientCommand>,
    pub broker_host: Option<BrokerHostRegistration>,
}

pub fn user_home_dir() -> PathBuf {
    if let Ok(profile) = env::var("USERPROFILE") {
        if !profile.trim().is_empty() {
            return PathBuf::from(profile);
        }
    }
    if let Ok(home) = env::var("HOME") {
        if !home.trim().is_empty() {
            return PathBuf::from(home);
        }
    }
    PathBuf::from(".")
}

pub fn mcp_manager_root() -> PathBuf {
    if let Ok(configured) = env::var("QZ_MCP_HOME") {
        if !configured.trim().is_empty() {
            return PathBuf::from(configured);
        }
    }
    let local = env::var("LOCALAPPDATA")
        .map(PathBuf::from)
        .unwrap_or_else(|_| user_home_dir().join(".local").join("share"));
    local.join("QZ").join("Mcp")
}

pub fn read_json_file(path: &Path) -> Option<Value> {
    let raw = fs::read_to_string(path).ok()?;
    let trimmed = raw.trim_start_matches('\u{feff}');
    serde_json::from_str(trimmed).ok()
}

pub fn write_json_atomic(path: &Path, value: &Value) -> Result<(), String> {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent).map_err(|e| format!("create_dir_failed: {e}"))?;
    }
    let tmp = path.with_extension("json.tmp");
    let text = serde_json::to_string_pretty(value).map_err(|e| format!("json_encode: {e}"))?;
    fs::write(&tmp, format!("{text}\n")).map_err(|e| format!("write_tmp: {e}"))?;
    fs::rename(&tmp, path).or_else(|_| {
        let _ = fs::remove_file(path);
        fs::rename(&tmp, path)
    }).map_err(|e| {
        let _ = fs::remove_file(&tmp);
        format!("rename_failed: {e}")
    })
}

pub fn read_broker_host_registration(mcp_root: &Path) -> Option<BrokerHostRegistration> {
    let reg_path = mcp_root.join("broker-host.json");
    let data = read_json_file(&reg_path)?;
    if data.get("schema")?.as_str()? != "shared_context_broker_host.v1" {
        return None;
    }
    let python = PathBuf::from(data.get("python")?.as_str()?);
    let source_root = PathBuf::from(data.get("source_root")?.as_str()?);
    let home = PathBuf::from(data.get("home")?.as_str()?);
    let team_home = PathBuf::from(data.get("team_home")?.as_str()?);
    if !python.is_file() || !source_root.is_dir() || !home.is_dir() || !team_home.is_dir() {
        return None;
    }
    let bind_host = data
        .get("bind_host")
        .and_then(|v| v.as_str())
        .unwrap_or("0.0.0.0")
        .to_string();
    let mut central_url = String::new();
    let mut port: u16 = 8766;
    if let Some(cfg) = read_json_file(&home.join("config.json")) {
        if let Some(url) = cfg.get("central").and_then(|c| c.get("url")).and_then(|u| u.as_str()) {
            central_url = url.trim().to_string();
            if let Some(port_str) = central_url.rsplit(':').next() {
                let digits = port_str.split('/').next().unwrap_or("");
                if let Ok(p) = digits.parse::<u16>() {
                    if p > 0 {
                        port = p;
                    }
                }
            }
        }
    }
    Some(BrokerHostRegistration {
        registration_path: reg_path,
        python,
        source_root,
        home,
        team_home,
        bind_host,
        central_url,
        port,
    })
}

fn find_sibling_frozen_client() -> Option<PathBuf> {
    let exe = env::current_exe().ok()?;
    let exe_dir = exe.parent()?;
    // Installed layout: releases/<sha>/shared-context-workbench/shared-context-workbench.exe
    // sibling:          releases/<sha>/shared-context-client/shared-context-client.exe
    let candidates = [
        exe_dir.join("shared-context-client.exe"),
        exe_dir
            .parent()
            .map(|p| p.join("shared-context-client").join("shared-context-client.exe"))
            .unwrap_or_default(),
    ];
    candidates.into_iter().find(|p| p.is_file())
}

fn find_dev_source_client() -> Option<ClientCommand> {
    let mut roots: Vec<PathBuf> = Vec::new();
    if let Ok(cwd) = env::current_dir() {
        for ancestor in cwd.ancestors().take(5) {
            roots.push(ancestor.to_path_buf());
        }
    }
    if let Ok(exe) = env::current_exe() {
        for ancestor in exe.ancestors().take(7) {
            roots.push(ancestor.to_path_buf());
        }
    }
    for root in roots {
        let src_dir = root.join("src");
        let venv_py = root.join(".venv").join("Scripts").join("python.exe");
        if src_dir.join("shared_context").join("cli.py").is_file() && venv_py.is_file() {
            return Some(ClientCommand {
                program: venv_py,
                prefix_args: vec!["-m".into(), "shared_context.cli".into()],
                python_path: Some(src_dir),
                is_frozen: false,
            });
        }
    }
    None
}

pub fn resolve_runtime() -> RuntimeContext {
    let mcp_root = mcp_manager_root();
    let broker_host = read_broker_host_registration(&mcp_root);
    let active = read_json_file(&mcp_root.join("shared-context-active.json"));

    let mut home = env::var("SHARED_CONTEXT_HOME")
        .ok()
        .filter(|s| !s.trim().is_empty())
        .map(PathBuf::from);
    let mut team_home = env::var("SHARED_CONTEXT_TEAM_HOME")
        .ok()
        .filter(|s| !s.trim().is_empty())
        .map(PathBuf::from);
    let mut client_cmd: Option<ClientCommand> = env::var("SHARED_CONTEXT_CLIENT_BIN")
        .ok()
        .filter(|s| !s.trim().is_empty())
        .map(PathBuf::from)
        .filter(|p| p.is_file())
        .map(|p| ClientCommand {
            program: p,
            prefix_args: vec!["cli".into()],
            python_path: None,
            is_frozen: true,
        });

    if let Some(ref act) = active {
        if home.is_none() {
            if let Some(h) = act.get("home").and_then(|v| v.as_str()) {
                if !h.trim().is_empty() {
                    home = Some(PathBuf::from(h));
                }
            }
        }
        if team_home.is_none() {
            if let Some(th) = act.get("team_home").and_then(|v| v.as_str()) {
                if !th.trim().is_empty() {
                    team_home = Some(PathBuf::from(th));
                }
            }
        }
        if client_cmd.is_none() {
            if let Some(exe) = act.get("executable").and_then(|v| v.as_str()) {
                let p = PathBuf::from(exe);
                if p.is_file() {
                    client_cmd = Some(ClientCommand {
                        program: p,
                        prefix_args: vec!["cli".into()],
                        python_path: None,
                        is_frozen: true,
                    });
                }
            }
        }
    }

    if client_cmd.is_none() {
        if let Some(sibling) = find_sibling_frozen_client() {
            client_cmd = Some(ClientCommand {
                program: sibling,
                prefix_args: vec!["cli".into()],
                python_path: None,
                is_frozen: true,
            });
        }
    }

    // If running on a broker host source machine with no frozen binary, reuse host python + source_root
    if client_cmd.is_none() {
        if let Some(ref bh) = broker_host {
            client_cmd = Some(ClientCommand {
                program: bh.python.clone(),
                prefix_args: vec!["-m".into(), "shared_context.cli".into()],
                python_path: Some(bh.source_root.join("src")),
                is_frozen: false,
            });
            if home.is_none() {
                home = Some(bh.home.clone());
            }
            if team_home.is_none() {
                team_home = Some(bh.team_home.clone());
            }
        }
    }

    if client_cmd.is_none() {
        client_cmd = find_dev_source_client();
    }

    let resolved_home = home.unwrap_or_else(|| {
        let user_home = user_home_dir();
        let dev = user_home.join(".shared-context-dev");
        let prod = user_home.join(".shared-context");
        if prod.join("identity.json").is_file() || prod.join("config.json").is_file() {
            prod
        } else if dev.join("identity.json").is_file() || dev.join("config.json").is_file() {
            dev
        } else {
            prod
        }
    });
    let resolved_team_home = team_home.unwrap_or_else(|| resolved_home.join("team-broker"));

    RuntimeContext {
        mcp_root,
        home: resolved_home,
        team_home: resolved_team_home,
        client_cmd,
        broker_host,
    }
}

pub fn read_sidecar_endpoint(ctx: &RuntimeContext) -> Option<(u16, String)> {
    let services = ctx.home.join("runtime").join("services");
    let record = read_json_file(&services.join("sidecar.json"))?;
    let port = record.get("port")?.as_u64()? as u16;
    if port == 0 {
        return None;
    }
    let auth = read_json_file(&services.join("sidecar-auth").join("auth.json"))
        .or_else(|| read_json_file(&ctx.home.join("runtime").join("auth.json")))?;
    let token = auth.get("token")?.as_str()?.trim().to_string();
    if token.is_empty() {
        return None;
    }
    Some((port, token))
}

pub fn read_broker_endpoint(bh: &BrokerHostRegistration) -> Option<(u16, String)> {
    let services = bh.home.join("runtime").join("services");
    let record = read_json_file(&services.join("broker.json"));
    let port = record
        .as_ref()
        .and_then(|r| r.get("port"))
        .and_then(|p| p.as_u64())
        .map(|p| p as u16)
        .unwrap_or(bh.port);
    let token = read_json_file(&bh.home.join("config.json"))
        .and_then(|c| c.get("central")?.get("token")?.as_str().map(|s| s.to_string()))
        .or_else(|| {
            read_json_file(&bh.team_home.parent()?.join("runtime").join("auth.json"))
                .and_then(|a| a.get("token")?.as_str().map(|s| s.to_string()))
        })
        .unwrap_or_default();
    if port == 0 || token.is_empty() {
        return None;
    }
    Some((port, token))
}
