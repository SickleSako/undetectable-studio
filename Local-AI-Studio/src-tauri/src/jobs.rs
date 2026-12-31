use super::*;
use std::collections::VecDeque;
use uuid::Uuid;

#[derive(Default)]
pub(super) struct Jobs {
    pub active: Option<String>,
    pub cancelling: bool,
    changing_server: bool,
    pub group: Option<ProcessGroup>,
    pub pid: Option<u32>,
    seq: u64,
    events: VecDeque<Value>,
}

// Reserve under the same mutex as start_job, before releasing the command thread.
pub(super) struct ServerReservation(Arc<Mutex<Jobs>>);

impl ServerReservation {
    pub fn acquire(slot: &Arc<Mutex<Jobs>>) -> Result<Self, String> {
        let mut jobs = slot.lock().map_err(err)?;
        if jobs.active.is_some() || jobs.changing_server {
            return Err("GPU busy".into());
        }
        jobs.changing_server = true;
        Ok(Self(slot.clone()))
    }
}

impl Drop for ServerReservation {
    fn drop(&mut self) {
        self.0
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .changing_server = false;
    }
}

impl Jobs {
    fn record(&mut self, id: &str, event: Value) -> Value {
        self.seq += 1;
        let msg = json!({"job_id":id,"seq":self.seq,"timestamp":now_ms(),
            "stage":event.get("stage").or_else(||event.get("type")),"event":event});
        if self.events.len() >= 128 {
            self.events.pop_front();
        }
        self.events.push_back(msg.clone());
        msg
    }
    pub fn cancel(&mut self) {
        self.cancelling = true;
        if let Some(group) = &self.group {
            group.terminate();
        }
    }
    pub fn recent(&self) -> Vec<Value> {
        self.events.iter().rev().take(30).map(|v|json!({"stage":v["stage"],"timestamp":v["timestamp"],"job_id":v["job_id"],"seq":v["seq"]})).collect()
    }
}

#[tauri::command]
pub(super) fn get_active_job_snapshot(state: State<'_, AppState>) -> Result<Value, String> {
    let jobs = state.jobs.lock().map_err(err)?;
    Ok(
        json!({"job_id":jobs.active,"cancelling":jobs.cancelling,"events":jobs.events,"last_seq":jobs.seq}),
    )
}

fn run(app: &AppHandle, state: &AppState, id: &str, mut payload: Value) -> Result<Value, String> {
    let paths = &state.paths;
    let _lease = acquire_gpu(paths, &state.persistent_server)?;
    if state.jobs.lock().map_err(err)?.cancelling {
        return Err("Cancelled".into());
    }
    payload["server_running"] = json!(is_llama_healthy(WARM_SERVER_PORT));
    payload["keep_server"] = json!(false);
    payload.as_object_mut().unwrap().remove("server_url");
    let mut child = worker(paths)
        .creation_flags(CREATE_NO_WINDOW | 4)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .map_err(err)?;
    let result = (|| {
        let group = ProcessGroup::attach(&child)?;
        group.resume(&child)?;
        {
            let mut jobs = state.jobs.lock().map_err(err)?;
            if jobs.cancelling {
                return Err("Cancelled".to_string());
            }
            jobs.pid = Some(child.id());
            jobs.group = Some(group);
        }
        let mut stderr = child.stderr.take().unwrap();
        let errors = std::thread::spawn(move || {
            let mut bytes = Vec::new();
            let _ = stderr.read_to_end(&mut bytes);
            String::from_utf8_lossy(&bytes)
                .chars()
                .take(1500)
                .collect::<String>()
        });
        serde_json::to_writer(child.stdin.take().unwrap(), &payload).map_err(err)?;
        let mut terminal = None;
        for line in BufReader::new(child.stdout.take().unwrap()).lines() {
            let Ok(event) = serde_json::from_str::<Value>(&line.map_err(err)?) else {
                continue;
            };
            match event["type"].as_str() {
                Some("result" | "error" | "cancelled") => terminal = Some(event),
                Some(_) => {
                    let msg = state.jobs.lock().map_err(err)?.record(id, event);
                    let _ = app.emit("studio-job-event", msg);
                }
                None => {}
            }
        }
        let status = child.wait().map_err(err)?;
        let details = errors.join().unwrap_or_default();
        terminal.ok_or_else(|| format!("Worker exited {status}. {details}"))
    })();
    if result.is_err() {
        let _ = child.kill();
        let _ = child.wait();
    }
    state.jobs.lock().map_err(err)?.group.take();
    result
}

#[tauri::command]
pub(super) async fn start_job(
    app: AppHandle,
    state: State<'_, AppState>,
    payload: Value,
) -> Result<Value, String> {
    if !payload.is_object() || !payload["action"].is_string() {
        return Err("Expected job action".into());
    }
    let id = Uuid::new_v4().to_string();
    {
        let mut jobs = state.jobs.lock().map_err(err)?;
        if jobs.active.is_some() || jobs.changing_server {
            return Err("A job or model change is already running".into());
        }
        jobs.active = Some(id.clone());
        jobs.cancelling = false;
        jobs.seq = 0;
        jobs.events.clear();
    }
    let job_id = id.clone();
    let launched = std::thread::Builder::new()
        .name("studio-worker".into())
        .spawn(move || {
            let state = app.state::<AppState>();
            let result = run(&app, &state, &job_id, payload);
            let msg = {
                let mut jobs = state.jobs.lock().unwrap_or_else(|e| e.into_inner());
                let event = if jobs.cancelling {
                    json!({"type":"cancelled"})
                } else {
                    result.unwrap_or_else(|message| json!({"type":"error","message":message}))
                };
                jobs.active = None;
                jobs.pid = None;
                jobs.cancelling = false;
                jobs.record(&job_id, event)
            };
            let _ = app.emit("studio-job-event", msg);
        });
    if let Err(e) = launched {
        state.jobs.lock().map_err(err)?.active = None;
        return Err(err(e));
    }
    Ok(json!({"job_id":id}))
}

#[tauri::command]
pub(super) fn cancel_job(
    state: State<'_, AppState>,
    job_id: Option<String>,
) -> Result<Value, String> {
    let mut jobs = state.jobs.lock().map_err(err)?;
    if jobs.active.is_none() || (job_id.is_some() && jobs.active != job_id) {
        return Ok(json!({"cancelled":false}));
    }
    jobs.cancel();
    Ok(json!({"cancelled":true,"status":"cancelling","job_id":jobs.active}))
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn server_reservation_releases_on_error_and_excludes_jobs() {
        let jobs = Arc::new(Mutex::new(Jobs::default()));
        {
            let _reservation = ServerReservation::acquire(&jobs).unwrap();
            assert!(ServerReservation::acquire(&jobs).is_err());
        }
        assert!(ServerReservation::acquire(&jobs).is_ok());
        jobs.lock().unwrap().active = Some("running".to_string());
        assert!(ServerReservation::acquire(&jobs).is_err());
    }

    #[test]
    fn retained_events_are_monotonic_and_bounded() {
        let mut j = Jobs::default();
        for n in 1..=130 {
            let msg = j.record("id", json!({"type":"progress","stage":"scoring"}));
            assert_eq!(msg["seq"], n);
            assert_eq!(msg["stage"], "scoring");
        }
        assert_eq!(j.events.len(), 128);
        assert_eq!(j.events.front().unwrap()["seq"], 3);
    }
}
