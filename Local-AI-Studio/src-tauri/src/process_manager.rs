use super::*;
use std::os::windows::io::AsRawHandle;
use windows_sys::Win32::{Foundation::CloseHandle, System::JobObjects::*};

// Retain a kernel handle, never reopen a process by PID. Children inherit containment.
pub(super) struct ProcessGroup(isize);
impl ProcessGroup {
    pub fn attach(child: &Child) -> Result<Self, String> {
        unsafe {
            let handle = CreateJobObjectW(std::ptr::null(), std::ptr::null());
            if handle.is_null() {
                return Err(err(std::io::Error::last_os_error()));
            }
            let group = Self(handle as isize);
            let mut info: JOBOBJECT_EXTENDED_LIMIT_INFORMATION = std::mem::zeroed();
            info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
            if SetInformationJobObject(
                handle,
                JobObjectExtendedLimitInformation,
                (&info as *const JOBOBJECT_EXTENDED_LIMIT_INFORMATION).cast(),
                std::mem::size_of_val(&info) as u32,
            ) == 0
                || AssignProcessToJobObject(handle, child.as_raw_handle()) == 0
            {
                return Err(err(std::io::Error::last_os_error()));
            }
            Ok(group)
        }
    }
    pub fn resume(&self, child: &Child) -> Result<(), String> {
        #[link(name = "ntdll")]
        extern "system" {
            fn NtResumeProcess(handle: *mut std::ffi::c_void) -> i32;
        }
        if unsafe { NtResumeProcess(child.as_raw_handle()) } < 0 {
            return Err("Cannot start supervised worker".into());
        }
        Ok(())
    }
    pub fn terminate(&self) {
        unsafe {
            TerminateJobObject(self.0 as _, 1);
        }
    }
}
impl Drop for ProcessGroup {
    fn drop(&mut self) {
        unsafe {
            CloseHandle(self.0 as _);
        }
    }
}

pub(super) struct PersistentServer {
    pub child: Child,
    pub lease: Arc<File>,
    pub model: String,
    pub ctx: u32,
    pub _group: ProcessGroup,
}
impl Drop for PersistentServer {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

pub(super) fn start_server(
    paths: StudioPaths,
    server_slot: Arc<Mutex<Option<PersistentServer>>>,
    model_id: Option<String>,
    ctx: u32,
) -> Result<Value, String> {
    let reg = run_worker_sync(&paths, json!({"action":"model_registry"}))?;
    let id = model_id
        .as_deref()
        .or(reg["default_model_id"].as_str())
        .ok_or("No installed model")?;
    let model = reg["humanizers"]
        .as_array()
        .ok_or("Invalid registry")?
        .iter()
        .find(|m| m["id"] == id && m["installed"] == true)
        .ok_or("Requested model unavailable")?;
    let model_path = PathBuf::from(model["file_path"].as_str().ok_or("Invalid model path")?);
    let lease = acquire_gpu(&paths, &server_slot)?;
    let mut guard = server_slot.lock().map_err(err)?;
    if let Some(s) = guard.as_mut() {
        if s.child.try_wait().map_err(err)?.is_none() && (s.model != id || s.ctx < ctx) {
            return Err("Stop the owned server before changing model or context".into());
        }
        if s.child.try_wait().map_err(err)?.is_some() {
            guard.take();
        }
    }
    if is_llama_healthy(WARM_SERVER_PORT) {
        if !matches_model(&model_path) {
            return Err("Port 8080 serves a different model".into());
        }
        return Ok(json!({
            "running":true, "already_running":true, "url":"http://127.0.0.1:8080",
            "model_id":id, "managed":guard.is_some()
        }));
    }
    if !paths.llama_server_exe.exists() {
        return Err(format!(
            "llama-server.exe not found at {}",
            paths.llama_server_exe.display()
        ));
    }
    let bin_dir = paths.humanizer_dir.join("bin");
    let log_path = paths.humanizer_dir.join("llama_server.log");
    let log_file =
        File::create(&log_path).map_err(|e| format!("Could not open llama_server.log: {}", e))?;
    let log_err = log_file
        .try_clone()
        .map_err(|e| format!("Could not clone log handle: {}", e))?;

    let old_path = std::env::var("PATH").unwrap_or_default();
    let new_path = format!("{};{}", bin_dir.display(), old_path);

    let slots = if ctx <= 8192 { 2 } else { 1 };
    let mut child = hidden_cmd(&paths.llama_server_exe)
        .creation_flags(CREATE_NO_WINDOW | 4)
        .current_dir(&bin_dir)
        .env("PATH", new_path)
        .args([
            "--model",
            &model_path.to_string_lossy(),
            "--host",
            "127.0.0.1",
            "--port",
            &WARM_SERVER_PORT.to_string(),
            "-c",
            &(ctx * slots).to_string(),
            "-np",
            &slots.to_string(),
            "-ngl",
            "99",
            "-fa",
            "on",
            "-ctk",
            "q8_0",
            "-ctv",
            "q8_0",
            "--no-webui",
        ])
        .stdout(Stdio::from(log_file))
        .stderr(Stdio::from(log_err))
        .spawn()
        .map_err(|e| format!("Failed to start llama-server.exe: {}", e))?;

    let pid = child.id();
    let group = ProcessGroup::attach(&child)
        .and_then(|group| {
            group.resume(&child)?;
            Ok(group)
        })
        .inspect_err(|_| {
            let _ = child.kill();
            let _ = child.wait();
        })?;
    let deadline = Instant::now() + Duration::from_secs(90);

    while Instant::now() < deadline {
        if let Ok(Some(status)) = child.try_wait() {
            let tail = fs::read_to_string(&log_path)
                .unwrap_or_default()
                .chars()
                .rev()
                .take(800)
                .collect::<String>()
                .chars()
                .rev()
                .collect::<String>();
            return Err(format!(
                "llama-server exited early ({}): {}",
                status,
                tail.trim()
            ));
        }
        if is_llama_healthy(WARM_SERVER_PORT) && matches_model(&model_path) {
            *guard = Some(PersistentServer {
                child,
                lease,
                model: id.to_string(),
                ctx,
                _group: group,
            });
            return Ok(json!({
                "running":true, "url":"http://127.0.0.1:8080", "pid":pid,
                "managed":true, "model_id":id, "already_running":false
            }));
        }
        std::thread::sleep(Duration::from_millis(350));
    }

    let _ = child.kill();
    let _ = child.wait();
    Err("Timed out waiting for the requested model.".to_string())
}

pub(super) fn acquire_gpu(
    paths: &StudioPaths,
    slot: &Mutex<Option<PersistentServer>>,
) -> Result<Arc<File>, String> {
    if let Some(s) = slot.lock().map_err(err)?.as_ref() {
        return Ok(s.lease.clone());
    }
    if paths.bridge_config.exists() {
        let snapshot = bridge::status(paths);
        if snapshot["online"] == true {
            if snapshot["queue_depth"].as_u64().unwrap_or(0) > 0 {
                return Err("Bridge GPU queue is busy".into());
            }
            if snapshot["gpu_reserved"] == true
                || snapshot["warm_server_managed"] == true
                || snapshot["mesmer_warm_model"].is_string()
            {
                bridge::call(paths, "/api/studio/stop", Some(json!({})), 15000)?;
            }
        }
    }
    let file = File::options()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .open(paths.studio_dir.join("backend/.gpu.lock"))
        .map_err(err)?;
    file.try_lock()
        .map_err(|_| "GPU in use by another Studio process".to_string())?;
    Ok(Arc::new(file))
}

pub(super) fn worker(paths: &StudioPaths) -> Command {
    let mut cmd = hidden_cmd(&paths.python_exe);
    cmd.arg("-u")
        .arg(&paths.worker_py)
        .env("STUDIO_BACKEND_DIR", paths.studio_dir.join("backend"))
        .env("STUDIO_HUMANIZER_DIR", &paths.humanizer_dir)
        .env("STUDIO_DETECTOR_DIR", &paths.detector_dir)
        .env("PYTHONUTF8", "1")
        .env("PYTHONIOENCODING", "utf-8");
    cmd
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn supervised_child_starts_and_releases() {
        let mut cmd = hidden_cmd("where.exe");
        let mut child = cmd
            .arg("where.exe")
            .stdout(Stdio::null())
            .creation_flags(CREATE_NO_WINDOW | 4)
            .spawn()
            .unwrap();
        let group = ProcessGroup::attach(&child).unwrap();
        group.resume(&child).unwrap();
        assert!(child.wait().unwrap().success())
    }
}
