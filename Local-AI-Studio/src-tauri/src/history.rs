use super::*;

#[derive(Default)]
pub(super) struct History {
    undo: Option<Vec<Value>>,
    recovery: Option<PathBuf>,
    persisted: bool,
}

impl History {
    fn read(&mut self, path: &Path) -> Result<Vec<Value>, String> {
        let bytes = match fs::read(path) {
            Ok(b) => b,
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(vec![]),
            Err(e) => return Err(err(e)),
        };
        match serde_json::from_slice::<Vec<Value>>(&bytes) {
            Ok(items) if items.iter().all(|v| v["id"].is_string()) => Ok(items),
            _ => {
                let backup = path.with_file_name(format!("history.corrupt.{}.json", now_ms()));
                fs::rename(path, &backup).map_err(err)?;
                self.recovery = Some(backup.clone());
                self.persisted = false;
                Err(format!(
                    "History corrupt. Original saved to {}",
                    backup.display()
                ))
            }
        }
    }
    fn save(&mut self, path: &Path, old: Vec<Value>, items: &[Value]) -> Result<(), String> {
        self.persisted = false;
        let mut tmp = tempfile::NamedTempFile::new_in(path.parent().ok_or("Invalid history path")?)
            .map_err(err)?;
        serde_json::to_writer(&mut tmp, items).map_err(err)?;
        tmp.as_file().sync_all().map_err(err)?;
        tmp.persist(path).map_err(err)?;
        self.undo = Some(old);
        self.persisted = true;
        Ok(())
    }
}

fn edit(state: &AppState, change: impl FnOnce(&mut Vec<Value>)) -> Result<Vec<Value>, String> {
    let path = &state.paths.history_file;
    let mut h = state.history.lock().map_err(err)?;
    let old = h.read(path)?;
    let mut items = old.clone();
    change(&mut items);
    h.save(path, old, &items)?;
    Ok(items)
}

#[tauri::command]
pub(super) fn load_history(state: State<'_, AppState>) -> Result<Vec<Value>, String> {
    state
        .history
        .lock()
        .map_err(err)?
        .read(&state.paths.history_file)
}
#[tauri::command]
pub(super) fn save_history_entry(
    state: State<'_, AppState>,
    entry: Value,
    retention: Option<usize>,
) -> Result<Vec<Value>, String> {
    if !entry["id"].is_string() {
        return Err("History entry requires a string id".into());
    }
    edit(&state, |items| {
        items.retain(|i| i["id"] != entry["id"]);
        items.insert(0, entry);
        items.truncate(retention.unwrap_or(60).clamp(1, 500));
    })
}
#[tauri::command]
pub(super) fn delete_history_entry(
    state: State<'_, AppState>,
    id: String,
) -> Result<Vec<Value>, String> {
    edit(&state, |items| items.retain(|i| i["id"] != id))
}
#[tauri::command]
pub(super) fn clear_history(state: State<'_, AppState>) -> Result<(), String> {
    edit(&state, Vec::clear).map(drop)
}
#[tauri::command]
pub(super) fn undo_history(state: State<'_, AppState>) -> Result<Vec<Value>, String> {
    let mut h = state.history.lock().map_err(err)?;
    let path = &state.paths.history_file;
    let items = h.undo.clone().ok_or("Nothing to undo")?;
    let old = h.read(path)?;
    h.save(path, old, &items)?;
    h.undo = None;
    Ok(items)
}
#[tauri::command]
pub(super) fn get_history_status(state: State<'_, AppState>) -> Result<Value, String> {
    let h = state.history.lock().map_err(err)?;
    Ok(
        json!({"persisted":h.persisted,"backup":h.recovery,"can_undo":h.undo.is_some(),"exists":state.paths.history_file.exists()}),
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn corrupt_history_is_quarantined_before_any_write() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("history.json");
        let mut h = History::default();
        assert!(h.read(&path).unwrap().is_empty());
        fs::write(&path, b"[broken").unwrap();
        assert!(h.read(&path).is_err());
        assert_eq!(fs::read(h.recovery.as_ref().unwrap()).unwrap(), b"[broken");
        let entries = vec![json!({"id":"one"})];
        h.save(&path, vec![], &entries).unwrap();
        h.save(&path, entries.clone(), &[]).unwrap();
        assert_eq!(h.undo, Some(entries));
        assert!(h.read(&path).unwrap().is_empty());
        assert_eq!(fs::read_dir(dir.path()).unwrap().count(), 2);
    }
}
