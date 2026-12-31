import {read, persist, emit} from "./store.js";
import {toast} from "./dom.js";

const stored = read("studio.events", []);
export const events = Array.isArray(stored) ? stored.slice(0,120) : [];
export function log(message, error = false) {
  events.unshift({timestamp:Date.now(), message:String(message).slice(0,1000), error});
  events.length = Math.min(120,events.length);
  persist("studio.events", events);
  emit("events");
}
export function failure(err, context = "Studio") {
  if (err?.reported) return err;
  const message = context + " · " + (err?.message ?? String(err));
  log(message,true);
  toast(message,true);
  return Object.assign(new Error(message), {reported:true});
}
const recent = new Map();
export async function invoke(command,args = {}) {
  try {
    if (!globalThis.__TAURI__?.core) throw Error("Open the desktop app to connect to the engine.");
    return await globalThis.__TAURI__.core.invoke(command,args);
  } catch (err) {
    const key = command + String(err);
    if (command.startsWith("get_") && Date.now() - (recent.get(key) ?? 0) < 60000) {
      throw Object.assign(new Error(String(err)), {reported:true});
    }
    recent.set(key,Date.now());
    throw failure(err,command);
  }
}

/** @type {import("./contract").Commands} */
export const api = {
  get_system_status: args => invoke("get_system_status",args),
  get_model_registry: () => invoke("get_model_registry"),
  get_diagnostics_snapshot: () => invoke("get_diagnostics_snapshot"),
  start_persistent_server: args => invoke("start_persistent_server",args),
  stop_persistent_server: () => invoke("stop_persistent_server"),
  inspect_files: args => invoke("inspect_files",args),
  extract_file_text: args => invoke("extract_file_text",args),
  export_text_docx: args => invoke("export_text_docx",args),
  export_text_file: args => invoke("export_text_file",args),
  pick_documents: () => invoke("pick_documents"),
  pick_output_folder: () => invoke("pick_output_folder"),
  pick_save_path: args => invoke("pick_save_path",args),
  open_path: args => invoke("open_path",args),
  reveal_in_explorer: args => invoke("reveal_in_explorer",args),
  start_job: args => invoke("start_job",args),
  cancel_job: args => invoke("cancel_job",args),
  get_active_job_snapshot: () => invoke("get_active_job_snapshot"),
  load_history: () => invoke("load_history"),
  save_history_entry: args => invoke("save_history_entry",args),
  delete_history_entry: args => invoke("delete_history_entry",args),
  clear_history: () => invoke("clear_history"),
  undo_history: () => invoke("undo_history"),
  get_history_status: () => invoke("get_history_status"),
  get_bridge_status: () => invoke("get_bridge_status"),
  bridge_stop_models: () => invoke("bridge_stop_models"),
  restart_mcp_bridge: () => invoke("restart_mcp_bridge"),
  bridge_job: args => invoke("bridge_job",args)
};

export function listenJobs(receive) {
  return globalThis.__TAURI__.event.listen("studio-job-event", ({payload}) => receive(payload));
}

// No event may be delivered until admission tells us which callbacks own it.
export function sequenceBuffer(deliver) {
  const pending = new Map();
  let active = null, cursor = 0;
  function drain() {
    const items = pending.get(active);
    while (items?.has(cursor + 1)) {
      const envelope = items.get(++cursor);
      items.delete(cursor);
      deliver(envelope);
    }
  }
  function push(envelope) {
    const {job_id:id,seq} = envelope;
    if (!id || !Number.isInteger(seq) || (active === id && seq <= cursor)) return;
    if (!pending.has(id)) pending.set(id,new Map());
    pending.get(id).set(seq,envelope);
    if (id === active) drain();
  }
  return {
    push,
    bind(id) { active = id; cursor = 0; drain(); },
    merge(snapshot) {
      const items = snapshot.events.filter(e => e.job_id === active).sort((a,b) => a.seq-b.seq);
      // Only the native replay window can establish that older events expired.
      if (items.length && items[0].seq > cursor + 1 && snapshot.last_seq >= 128) cursor = items[0].seq - 1;
      items.forEach(push);
      drain();
    },
    close() { pending.clear(); active = null; cursor = 0; }
  };
}
