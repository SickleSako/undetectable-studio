use super::*;
use serde::Deserialize;

fn client(ms: u64) -> Result<reqwest::blocking::Client, String> {
    reqwest::blocking::Client::builder()
        .no_proxy()
        .redirect(reqwest::redirect::Policy::none())
        .connect_timeout(Duration::from_millis(900))
        .timeout(Duration::from_millis(ms))
        .build()
        .map_err(err)
}

#[derive(Deserialize)]
struct Connection {
    port: u16,
    token: Option<String>,
    api_token: Option<String>,
}

pub(super) fn call(
    paths: &StudioPaths,
    route: &str,
    body: Option<Value>,
    timeout: u64,
) -> Result<Value, String> {
    let bytes = fs::read(&paths.bridge_config).map_err(err)?;
    let cfg: Connection =
        serde_json::from_slice(bytes.strip_prefix(b"\xef\xbb\xbf").unwrap_or(&bytes))
            .map_err(err)?;
    let token = cfg
        .token
        .filter(|t| !t.trim().is_empty())
        .or(cfg.api_token)
        .filter(|t| !t.trim().is_empty())
        .ok_or("Missing bridge token")?;
    let url = format!("http://127.0.0.1:{}{}", cfg.port, route);
    let client = client(timeout)?;
    let request = if let Some(data) = body {
        client.post(url).json(&data)
    } else {
        client.get(url)
    };
    let response = request
        .bearer_auth(token)
        .send()
        .map_err(err)?
        .error_for_status()
        .map_err(err)?;
    let result: Value = response.json().map_err(err)?;
    if !result.is_object() || (result.get("error").is_some() && result.get("job_id").is_none()) {
        return Err("Invalid bridge response".into());
    }
    if route == "/api/status"
        && (result["service"] != "local-ai-studio-bridge"
            || !result["busy"].is_boolean()
            || !result["queue_depth"].is_u64())
    {
        return Err("Invalid bridge status".into());
    }
    Ok(result)
}

pub(super) fn status(paths: &StudioPaths) -> Value {
    match call(paths, "/api/status", None, 2500) {
        Ok(mut v) => {
            v["online"] = json!(true);
            v
        }
        Err(e) => json!({"online":false,"error":e}),
    }
}

#[tauri::command]
pub(super) async fn get_bridge_status(state: State<'_, AppState>) -> Result<Value, String> {
    let paths = state.paths.clone();
    tauri::async_runtime::spawn_blocking(move || status(&paths))
        .await
        .map_err(err)
}

#[tauri::command]
pub(super) async fn bridge_stop_models(state: State<'_, AppState>) -> Result<Value, String> {
    let paths = state.paths.clone();
    tauri::async_runtime::spawn_blocking(move || {
        call(
            &paths,
            "/api/studio/stop",
            Some(json!({"close_gui":false})),
            15000,
        )
    })
    .await
    .map_err(err)?
}

#[tauri::command]
pub(super) async fn restart_mcp_bridge(state: State<'_, AppState>) -> Result<Value, String> {
    let paths = state.paths.clone();
    tauri::async_runtime::spawn_blocking(move || {
        let old = status(&paths);
        if old["busy"] == true || old["queue_depth"].as_u64().unwrap_or(0) > 0 {
            return Err("Bridge has active jobs".into());
        }
        if old["online"] == true {
            call(&paths, "/api/studio/stop", Some(json!({})), 15000)?;
        }
        let script = paths.studio_dir.join("mcp_bridge/Start-MCP-Bridge.ps1");
        let output = hidden_cmd("powershell.exe")
            .args(["-NoProfile", "-ExecutionPolicy", "Bypass", "-File"])
            .arg(script)
            .arg("-Restart")
            .output()
            .map_err(err)?;
        if !output.status.success() {
            return Err(String::from_utf8_lossy(&output.stderr).into_owned());
        }
        let deadline = Instant::now() + Duration::from_secs(25);
        while Instant::now() < deadline {
            let mut current = status(&paths);
            if current["online"] == true
                && (old["instance_id"].is_null() || old["instance_id"] != current["instance_id"])
            {
                current["restarted"] = json!(true);
                return Ok(current);
            }
            std::thread::sleep(Duration::from_millis(400));
        }
        Err("Restart did not produce an authenticated bridge response".into())
    })
    .await
    .map_err(err)?
}

pub(super) fn is_llama_healthy(port: u16) -> bool {
    client(1100)
        .and_then(|c| {
            c.get(format!("http://127.0.0.1:{port}/health"))
                .send()
                .map_err(err)?
                .error_for_status()
                .map_err(err)?
                .json::<Value>()
                .map_err(err)
        })
        .is_ok_and(|v| v["status"] == "ok")
}

pub(super) fn matches_model(path: &Path) -> bool {
    let Ok(c) = client(1500) else { return false };
    let Ok(res) = c.get("http://127.0.0.1:8080/v1/models").send() else {
        return false;
    };
    let Ok(data) = res.json::<Value>() else {
        return false;
    };
    data["data"].as_array().is_some_and(|a| {
        a.len() == 1
            && a[0]["id"]
                .as_str()
                .is_some_and(|s| Path::new(s).file_name() == path.file_name())
    })
}

/// Restrict the WebView to the job protocol. Never return bearer credentials.
#[tauri::command]
pub(super) async fn bridge_job(
    state: State<'_, AppState>,
    operation: String,
    job_id: Option<String>,
    payload: Option<Value>,
    cursor: Option<u32>,
    limit: Option<u32>,
) -> Result<Value, String> {
    let paths = state.paths.clone();
    let id = job_id.unwrap_or_default();
    if !matches!(operation.as_str(), "list" | "submit")
        && (id.len() != 32 || !id.bytes().all(|c| c.is_ascii_hexdigit()))
    {
        return Err("Invalid job ID".into());
    }
    let (path, body) = match operation.as_str() {
        "list" => ("/api/jobs".into(), None),
        "submit" => (
            "/api/jobs".into(),
            Some(payload.ok_or("Missing job payload")?),
        ),
        "get" => (format!("/api/jobs/{id}"), None),
        "cancel" => (format!("/api/jobs/{id}/cancel"), Some(json!({}))),
        "diagnostics" => (
            format!(
                "/api/jobs/{id}/diagnostics?cursor={}&limit={}",
                cursor.unwrap_or(0),
                limit.unwrap_or(20).clamp(1, 100)
            ),
            None,
        ),
        _ => return Err("Unknown bridge operation".into()),
    };
    tauri::async_runtime::spawn_blocking(move || call(&paths, &path, body, 10000))
        .await
        .map_err(err)?
}
