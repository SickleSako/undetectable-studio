#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use serde::Serialize;
use serde_json::{json, Value};
use std::ffi::OsStr;
use std::fs::{self, File};
use std::io::{BufRead, BufReader, Read, Write};

use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};

use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};
use tauri::menu::{Menu, MenuItem, PredefinedMenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::{AppHandle, Emitter, Manager, RunEvent, State, WindowEvent};
use tauri_plugin_dialog::DialogExt;

#[cfg(windows)]
use std::os::windows::process::CommandExt;

#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

const WARM_SERVER_PORT: u16 = 8080;

fn hidden_cmd(program: impl AsRef<OsStr>) -> Command {
    let mut cmd = Command::new(program);
    #[cfg(windows)]
    {
        cmd.creation_flags(CREATE_NO_WINDOW);
    }
    cmd
}

mod bridge;
mod history;
mod jobs;
mod process_manager;
use bridge::*;
use history::*;
use jobs::*;
use process_manager::*;

fn err(e: impl std::fmt::Display) -> String {
    e.to_string()
}
fn now_ms() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_millis() as u64
}

#[derive(Clone, Serialize)]
struct StudioPaths {
    studio_dir: PathBuf,
    humanizer_dir: PathBuf,
    detector_dir: PathBuf,
    python_exe: PathBuf,
    worker_py: PathBuf,
    llama_server_exe: PathBuf,
    humanizer_model: PathBuf,
    detector_model: PathBuf,
    detector_9b_model: PathBuf,
    history_file: PathBuf,
    default_output_dir: PathBuf,
    bridge_config: PathBuf,
}

impl StudioPaths {
    fn resolve() -> Self {
        let mut studio_dir = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .unwrap()
            .to_owned();
        if let Ok(exe) = std::env::current_exe() {
            let mut cur = exe.parent().map(Path::to_path_buf);
            for _ in 0..5 {
                if let Some(dir) = cur {
                    if dir.join("backend").join("studio_worker.py").exists() {
                        studio_dir = dir;
                        break;
                    }
                    cur = dir.parent().map(Path::to_path_buf);
                } else {
                    break;
                }
            }
        }
        let parent_root = studio_dir
            .parent()
            .map(Path::to_path_buf)
            .unwrap_or_default();
        let humanizer_dir = parent_root.join("Local-AI-Humanizer");
        let detector_dir = parent_root.join("Local-AI-Detector");
        let python_exe = detector_dir
            .join(".venv")
            .join("Scripts")
            .join("python.exe");
        let worker_py = studio_dir.join("backend").join("studio_worker.py");
        let llama_server_exe = humanizer_dir.join("bin").join("llama-server.exe");
        let humanizer_model = humanizer_dir.join("model").join("humanizer-12b-Q6_K.gguf");
        let detector_model = detector_dir
            .join("model")
            .join("int8")
            .join("model.safetensors");
        let detector_9b_model = detector_dir
            .join("model-9b")
            .join("int8")
            .join("model.safetensors");
        let history_file = studio_dir.join("history.json");
        let default_output_dir = parent_root.join("Humanized_Docs");
        let bridge_config = studio_dir.join("mcp_bridge").join("bridge_config.json");

        Self {
            studio_dir,
            humanizer_dir,
            detector_dir,
            python_exe,
            worker_py,
            llama_server_exe,
            humanizer_model,
            detector_model,
            detector_9b_model,
            history_file,
            default_output_dir,
            bridge_config,
        }
    }
}

struct AppState {
    paths: StudioPaths,
    jobs: Arc<Mutex<Jobs>>,
    history: Mutex<History>,
    persistent_server: Arc<Mutex<Option<PersistentServer>>>,
}

impl AppState {
    fn new() -> Self {
        Self {
            paths: StudioPaths::resolve(),
            jobs: Arc::default(),
            history: Mutex::default(),
            persistent_server: Arc::default(),
        }
    }
    fn shutdown_all(&self) {
        if let Ok(mut j) = self.jobs.lock() {
            j.cancel();
        }
        if let Ok(mut srv) = self.persistent_server.lock() {
            srv.take();
        }
    }
}

#[derive(Serialize)]
struct GpuStatus {
    name: String,
    vram_used_mib: u32,
    vram_total_mib: u32,
    gpu_util_pct: u32,
    temp_c: u32,
}

#[derive(Serialize)]
struct SystemStatus {
    gpu: Option<GpuStatus>,
    llama_server_running: bool,
    llama_server_managed: bool,
    llama_server_url: Option<String>,
    humanizer_model_ready: bool,
    llama_bin_ready: bool,
    detector_model_ready: bool,
    detector_9b_model_ready: bool,
    python_ready: bool,
    active_job_id: Option<String>,
    default_output_dir: String,
    paths: StudioPaths,
}

fn query_gpu() -> Option<GpuStatus> {
    let out = hidden_cmd("nvidia-smi")
        .args([
            "--query-gpu=name,memory.used,memory.total,utilization.gpu,temperature.gpu",
            "--format=csv,noheader,nounits",
        ])
        .output()
        .ok()?;
    if !out.status.success() {
        return None;
    }
    let text = String::from_utf8_lossy(&out.stdout);
    let line = text.lines().next()?.trim();
    let parts: Vec<&str> = line.split(',').map(|s| s.trim()).collect();
    if parts.len() < 5 {
        return None;
    }
    Some(GpuStatus {
        name: parts[0].to_string(),
        vram_used_mib: parts[1]
            .parse::<f32>()
            .map(|v| v.round() as u32)
            .unwrap_or(0),
        vram_total_mib: parts[2]
            .parse::<f32>()
            .map(|v| v.round() as u32)
            .unwrap_or(0),
        gpu_util_pct: parts[3]
            .parse::<f32>()
            .map(|v| v.round() as u32)
            .unwrap_or(0),
        temp_c: parts[4]
            .parse::<f32>()
            .map(|v| v.round() as u32)
            .unwrap_or(0),
    })
}

#[tauri::command]
async fn get_system_status(
    state: State<'_, AppState>,
    skip_gpu: Option<bool>,
) -> Result<SystemStatus, String> {
    let paths = state.paths.clone();
    let skip_gpu_flag = skip_gpu.unwrap_or(false);
    let active_job_id = state.jobs.lock().map_err(err)?.active.clone();
    let mut managed = false;
    if let Ok(mut guard) = state.persistent_server.lock() {
        if let Some(srv) = guard.as_mut() {
            match srv.child.try_wait() {
                Ok(None) => managed = true,
                _ => {
                    *guard = None;
                }
            }
        }
    }

    let (gpu, healthy) = tauri::async_runtime::spawn_blocking(move || {
        let gpu_info = if skip_gpu_flag { None } else { query_gpu() };
        (gpu_info, is_llama_healthy(WARM_SERVER_PORT))
    })
    .await
    .map_err(|e| e.to_string())?;

    Ok(SystemStatus {
        gpu,
        llama_server_running: healthy,
        llama_server_managed: managed && healthy,
        llama_server_url: if healthy {
            Some(format!("http://127.0.0.1:{}", WARM_SERVER_PORT))
        } else {
            None
        },
        humanizer_model_ready: paths.humanizer_model.exists()
            || paths
                .humanizer_dir
                .join("model/Smaug-Humanizer-Q6_K.gguf")
                .exists(),
        llama_bin_ready: paths.llama_server_exe.exists(),
        detector_model_ready: paths.detector_model.exists(),
        detector_9b_model_ready: paths.detector_9b_model.exists(),
        python_ready: paths.python_exe.exists() && paths.worker_py.exists(),
        active_job_id,
        default_output_dir: paths.default_output_dir.to_string_lossy().to_string(),
        paths,
    })
}

#[tauri::command]
async fn start_persistent_server(
    state: State<'_, AppState>,
    ctx_size: Option<u32>,
    model_id: Option<String>,
) -> Result<Value, String> {
    let paths = state.paths.clone();
    let server_slot = state.persistent_server.clone();
    let ctx = ctx_size.unwrap_or(4096);
    let reservation = ServerReservation::acquire(&state.jobs)?;
    tauri::async_runtime::spawn_blocking(move || {
        let _reservation = reservation;
        start_server(paths, server_slot, model_id, ctx)
    })
    .await
    .map_err(err)?
}

#[tauri::command]
async fn stop_persistent_server(state: State<'_, AppState>) -> Result<Value, String> {
    let reservation = ServerReservation::acquire(&state.jobs)?;
    let server_slot = Arc::clone(&state.persistent_server);
    tauri::async_runtime::spawn_blocking(move || {
        let _reservation = reservation;
        let server = server_slot.lock().map_err(err)?.take();
        let stopped = server.is_some();
        drop(server);
        Ok(json!({ "stopped": stopped }))
    })
    .await
    .map_err(err)?
}

fn run_worker_sync(paths: &StudioPaths, payload: Value) -> Result<Value, String> {
    if !paths.python_exe.exists() {
        return Err(format!(
            "Python environment not found at {}",
            paths.python_exe.display()
        ));
    }
    if !paths.worker_py.exists() {
        return Err(format!(
            "Backend worker not found at {}",
            paths.worker_py.display()
        ));
    }

    let mut child = worker(paths)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .map_err(|e| format!("Failed to spawn Python worker: {}", e))?;

    if let Some(mut stdin) = child.stdin.take() {
        let body = serde_json::to_string(&payload).map_err(|e| e.to_string())?;
        stdin.write_all(body.as_bytes()).map_err(|e| {
            let _ = child.kill();
            let _ = child.wait();
            format!("Failed writing to worker stdin: {}", e)
        })?;
    }

    let output = child
        .wait_with_output()
        .map_err(|e| format!("Failed waiting for worker: {}", e))?;
    let stdout = String::from_utf8_lossy(&output.stdout);
    let stderr = String::from_utf8_lossy(&output.stderr);

    let mut last_result: Option<Value> = None;
    let mut last_error: Option<String> = None;
    for line in stdout.lines() {
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        if let Ok(val) = serde_json::from_str::<Value>(trimmed) {
            match val.get("type").and_then(|v| v.as_str()) {
                Some("result") => last_result = val.get("data").cloned(),
                Some("error") => {
                    last_error = val
                        .get("message")
                        .and_then(|v| v.as_str())
                        .map(|s| s.to_string());
                }
                _ => {}
            }
        }
    }

    if let Some(err) = last_error {
        return Err(err);
    }
    if let Some(res) = last_result {
        return Ok(res);
    }
    Err(format!(
        "Worker exited ({}) without a result. {}",
        output.status,
        stderr.trim()
    ))
}

#[tauri::command]
async fn inspect_files(state: State<'_, AppState>, paths: Vec<String>) -> Result<Value, String> {
    let sp = state.paths.clone();
    tauri::async_runtime::spawn_blocking(move || {
        run_worker_sync(&sp, json!({ "action": "inspect_files", "paths": paths }))
    })
    .await
    .map_err(|e| e.to_string())?
}

#[tauri::command]
async fn extract_file_text(state: State<'_, AppState>, path: String) -> Result<Value, String> {
    let sp = state.paths.clone();
    tauri::async_runtime::spawn_blocking(move || {
        run_worker_sync(&sp, json!({ "action": "extract_file_text", "path": path }))
    })
    .await
    .map_err(|e| e.to_string())?
}

#[tauri::command]
async fn export_text_docx(
    state: State<'_, AppState>,
    text: String,
    output_path: String,
) -> Result<Value, String> {
    let sp = state.paths.clone();
    tauri::async_runtime::spawn_blocking(move || {
        run_worker_sync(
            &sp,
            json!({
                "action": "export_text_docx",
                "text": text,
                "output_path": output_path
            }),
        )
    })
    .await
    .map_err(|e| e.to_string())?
}

#[tauri::command]
async fn export_text_file(path: String, content: String) -> Result<Value, String> {
    tauri::async_runtime::spawn_blocking(move || {
        let path = PathBuf::from(path);
        let stem = path
            .file_stem()
            .ok_or_else(|| "Invalid filename".to_string())?
            .to_string_lossy();
        let parent = path.parent().ok_or("Invalid output path")?;
        fs::create_dir_all(parent).map_err(err)?;
        let mut tmp = tempfile::NamedTempFile::new_in(parent).map_err(err)?;
        tmp.write_all(content.as_bytes()).map_err(err)?;
        tmp.as_file().sync_all().map_err(err)?;
        let mut out = path.clone();
        for i in 2.. {
            match tmp.persist_noclobber(&out) {
                Ok(_) => break,
                Err(e) if e.error.kind() == std::io::ErrorKind::AlreadyExists => {
                    tmp = e.file;
                    out = path.with_file_name(format!("{} ({})", stem, i));
                    if let Some(ext) = path.extension() {
                        out.set_extension(ext);
                    }
                }
                Err(e) => return Err(err(e)),
            }
        }
        Ok(json!({"output":out,"bytes":content.len()}))
    })
    .await
    .map_err(|e| e.to_string())?
}

#[tauri::command]
async fn get_model_registry(state: State<'_, AppState>) -> Result<Value, String> {
    let paths = state.paths.clone();
    tauri::async_runtime::spawn_blocking(move || {
        run_worker_sync(&paths, json!({"action":"model_registry"}))
    })
    .await
    .map_err(err)?
}

#[tauri::command]
async fn get_diagnostics_snapshot(state: State<'_, AppState>) -> Result<Value, String> {
    let paths = state.paths.clone();
    let (pid, recent) = {
        let j = state.jobs.lock().map_err(err)?;
        (j.pid, j.recent())
    };
    let srv = state.persistent_server.clone();
    tauri::async_runtime::spawn_blocking(move||{
        let llama=srv.lock().ok().and_then(|s|s.as_ref().map(|s|s.child.id()));
        json!({"owned_processes":{"worker_pid":pid,"llama_pid":llama},"gpu":query_gpu(),"bridge":bridge::status(&paths),"recent_events":recent})
    }).await.map_err(err)
}

#[tauri::command]
async fn pick_documents(app: AppHandle) -> Result<Vec<String>, String> {
    tauri::async_runtime::spawn_blocking(move || {
        let picked = app
            .dialog()
            .file()
            .set_title("Select Word, Text, or Markdown Files")
            .add_filter("Supported Documents", &["docx", "txt", "md", "markdown"])
            .add_filter("Word Documents", &["docx"])
            .add_filter("Text & Markdown", &["txt", "md", "markdown"])
            .blocking_pick_files();

        let mut out = Vec::new();
        if let Some(list) = picked {
            for fp in list {
                if let Ok(pb) = fp.into_path() {
                    out.push(pb.to_string_lossy().to_string());
                }
            }
        }
        Ok(out)
    })
    .await
    .map_err(|e| e.to_string())?
}

#[tauri::command]
async fn pick_output_folder(app: AppHandle) -> Result<Option<String>, String> {
    tauri::async_runtime::spawn_blocking(move || {
        let picked = app
            .dialog()
            .file()
            .set_title("Select Output Folder for Humanized Files")
            .blocking_pick_folder();
        Ok(picked
            .and_then(|fp| fp.into_path().ok())
            .map(|p| p.to_string_lossy().to_string()))
    })
    .await
    .map_err(|e| e.to_string())?
}

#[tauri::command]
async fn pick_save_path(
    app: AppHandle,
    default_name: String,
    kind: String,
) -> Result<Option<String>, String> {
    tauri::async_runtime::spawn_blocking(move || {
        let mut builder = app
            .dialog()
            .file()
            .set_title("Export Humanized Output")
            .set_file_name(&default_name);
        builder = match kind.as_str() {
            "docx" => builder.add_filter("Word Document", &["docx"]),
            "md" => builder.add_filter("Markdown", &["md"]),
            _ => builder.add_filter("Text File", &["txt"]),
        };
        let picked = builder.blocking_save_file();
        Ok(picked
            .and_then(|fp| fp.into_path().ok())
            .map(|p| p.to_string_lossy().to_string()))
    })
    .await
    .map_err(|e| e.to_string())?
}

#[tauri::command]
fn open_path(path: String) -> Result<(), String> {
    let p = PathBuf::from(path);
    if !p.is_absolute()
        || !p.exists()
        || (!p.is_dir()
            && !matches!(
                p.extension()
                    .and_then(OsStr::to_str)
                    .unwrap_or("")
                    .to_ascii_lowercase()
                    .as_str(),
                "txt" | "md" | "markdown" | "docx" | "pptx" | "pdf" | "log" | "json"
            ))
    {
        return Err("Expected an existing document or directory".into());
    }
    hidden_cmd("explorer.exe").arg(p).spawn().map_err(err)?;
    Ok(())
}

#[tauri::command]
fn reveal_in_explorer(path: String) -> Result<(), String> {
    let p = PathBuf::from(path);
    if !p.is_absolute() || !p.exists() {
        return Err("Path not found".into());
    }
    if p.is_dir() {
        return open_path(p.to_string_lossy().into_owned());
    }
    let mut selection = std::ffi::OsString::from("/select,");
    selection.push(p);
    hidden_cmd("explorer.exe")
        .arg(selection)
        .spawn()
        .map_err(err)?;
    Ok(())
}

fn show_main_window(app: &AppHandle) {
    if let Some(win) = app.get_webview_window("main") {
        let _ = win.show();
        let _ = win.unminimize();
        let _ = win.set_focus();
    }
}

fn main() {
    let app = tauri::Builder::default()
        .plugin(tauri_plugin_dialog::init())
        .manage(AppState::new())
        .setup(|app| {
            let open_item =
                MenuItem::with_id(app, "open", "Open Undetectable Studio", true, None::<&str>)?;
            let status_item = MenuItem::with_id(
                app,
                "bridge_status",
                "MCP Bridge: Checking…",
                false,
                None::<&str>,
            )?;
            let sep1 = PredefinedMenuItem::separator(app)?;
            let restart_item = MenuItem::with_id(
                app,
                "restart_bridge",
                "Restart MCP Bridge",
                true,
                None::<&str>,
            )?;
            let unload_item = MenuItem::with_id(
                app,
                "unload_vram",
                "Unload Bridge VRAM",
                true,
                None::<&str>,
            )?;
            let sep2 = PredefinedMenuItem::separator(app)?;
            let quit_item =
                MenuItem::with_id(app, "quit", "Quit Undetectable Studio", true, None::<&str>)?;

            let menu = Menu::with_items(
                app,
                &[
                    &open_item,
                    &status_item,
                    &sep1,
                    &restart_item,
                    &unload_item,
                    &sep2,
                    &quit_item,
                ],
            )?;

            let mut tray_builder = TrayIconBuilder::with_id("undetectable-tray")
                .tooltip("Undetectable Studio — Checking MCP Bridge…")
                .menu(&menu)
                .show_menu_on_left_click(false)
                .on_menu_event(|app, event| match event.id.as_ref() {
                    "open" => show_main_window(app),
                    "restart_bridge" => {
                        let paths = app.state::<AppState>().paths.clone();
                        std::thread::spawn(move || {
                            let old = bridge::status(&paths);
                            if old["busy"] == true || old["queue_depth"].as_u64().unwrap_or(0) > 0 {
                                return;
                            }
                            if old["online"] == true {
                                let _ =
                                    bridge::call(&paths, "/api/studio/stop", Some(json!({})), 15000);
                            }
                            let script = paths.studio_dir.join("mcp_bridge/Start-MCP-Bridge.ps1");
                            let _ = hidden_cmd("powershell.exe")
                                .args(["-NoProfile", "-ExecutionPolicy", "Bypass", "-File"])
                                .arg(script)
                                .arg("-Restart")
                                .output();
                        });
                    }
                    "unload_vram" => {
                        let paths = app.state::<AppState>().paths.clone();
                        std::thread::spawn(move || {
                            let _ = bridge::call(
                                &paths,
                                "/api/studio/stop",
                                Some(json!({"close_gui": false})),
                                15000,
                            );
                        });
                    }
                    "quit" => {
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
                });

            if let Some(icon) = app.default_window_icon() {
                tray_builder = tray_builder.icon(icon.clone());
            }
            let tray = tray_builder.build(app)?;

            let poll_paths = app.state::<AppState>().paths.clone();
            let poll_status_item = status_item.clone();
            std::thread::spawn(move || loop {
                let st = bridge::status(&poll_paths);
                let online = st["online"] == true;
                let busy = st["busy"] == true;
                let q = st["queue_depth"].as_u64().unwrap_or(0);
                let (label, tip) = if online {
                    if busy || q > 0 {
                        (
                            format!("MCP Bridge: Busy ({} queued) · 127.0.0.1:8765", q),
                            format!("Undetectable Studio — MCP Bridge Busy ({} queued)", q),
                        )
                    } else if let Some(model) =
                        st["resident_gpu_model"].as_str().filter(|s| !s.is_empty())
                    {
                        (
                            format!("MCP Bridge: Online ({}) · 127.0.0.1:8765", model),
                            format!("Undetectable Studio — MCP Bridge Online ({})", model),
                        )
                    } else {
                        (
                            "MCP Bridge: Online · 127.0.0.1:8765".to_string(),
                            "Undetectable Studio — MCP Bridge Online".to_string(),
                        )
                    }
                } else {
                    (
                        "MCP Bridge: Offline".to_string(),
                        "Undetectable Studio — MCP Bridge Offline".to_string(),
                    )
                };
                let _ = poll_status_item.set_text(label);
                let _ = tray.set_tooltip(Some(tip));
                std::thread::sleep(Duration::from_secs(10));
            });

            Ok(())
        })
        .on_window_event(|window, event| {
            if window.label() == "main" {
                if let WindowEvent::CloseRequested { api, .. } = event {
                    api.prevent_close();
                    let _ = window.hide();
                }
            }
        })
        .invoke_handler(tauri::generate_handler![
            bridge_job,
            get_model_registry,
            get_active_job_snapshot,
            get_diagnostics_snapshot,
            undo_history,
            get_history_status,
            get_system_status,
            start_persistent_server,
            stop_persistent_server,
            inspect_files,
            extract_file_text,
            start_job,
            cancel_job,
            pick_documents,
            pick_output_folder,
            pick_save_path,
            export_text_docx,
            export_text_file,
            open_path,
            reveal_in_explorer,
            load_history,
            save_history_entry,
            delete_history_entry,
            clear_history,
            get_bridge_status,
            bridge_stop_models,
            restart_mcp_bridge,
        ])
        .build(tauri::generate_context!())
        .expect("error while building Undetectable Studio");

    app.run(|app_handle, event| {
        if let RunEvent::Exit = event {
            if let Some(state) = app_handle.try_state::<AppState>() {
                state.shutdown_all();
            }
        }
    });
}
