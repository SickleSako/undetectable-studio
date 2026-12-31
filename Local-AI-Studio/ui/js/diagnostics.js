import {$,all,el,formatLabel,copyText,ask,pretty,toast} from "./dom.js";
import {state,emit,watch,persist} from "./store.js";
import {api,events,log,failure} from "./ipc.js";

let snapshot = null, busy = false, fetching = false;
const gib = mib => (mib/1024).toFixed(1);
function renderLog() {
  const entries = [...events,...(snapshot?.recent_events ?? []).map(e=>({
    timestamp:e.timestamp,message:e.job_id + " · #" + e.seq + " · " + pretty(e.stage)
  }))].sort((a,b)=>b.timestamp-a.timestamp);
  $("events").replaceChildren(...entries.slice(0,120).map(e=>{
    const li = el("li",null,e.error ? "error" : "");
    li.append(el("time",new Date(e.timestamp).toLocaleTimeString())," ",e.message);
    return li;
  }));
}
function controls() {
  const b = state.bridge, s = state.status;
  for (const button of all("[data-engine]")) {
    const action = button.dataset.engine;
    button.disabled = busy || !!state.job || ({
      start:!s || s.llama_server_running || !state.registry?.humanizers.some(m=>m.id === state.prefs.model && m.installed),
      stop:!s?.llama_server_managed,
      unload:!b?.online || b.busy || b.queue_depth > 0,
      restart:b?.busy || b?.queue_depth > 0
    })[action];
  }
}
function renderInventory() {
  const list = $("processes"), b = state.bridge, owned = snapshot?.owned_processes;
  list.replaceChildren();
  function add(pid,owner,model,port,status) {
    if (!pid) return;
    const row = el("tr");
    for (const value of [pid,owner,model,port,status]) row.append(el("td",value ?? "—"));
    list.append(row);
  }
  add(owned?.worker_pid,"Studio worker",state.job?.action,null,"Running");
  add(owned?.llama_pid ?? state.server?.pid,"Studio",state.server?.model_id,8080,state.status?.llama_server_running ? "Warm" : "Owned");
  add(b?.owned_processes?.llama_pid,"Bridge",b?.resident_gpu_model,null,b?.warm_server_online ? "Warm" : "Owned");
  add(b?.owned_processes?.mesmer_pid,"Bridge",b?.mesmer_warm_model,null,b?.mesmer_warm_device);
  if (!list.children.length) {
    const tr = el("tr"), td = el("td",snapshot ? "No owned processes reported" : "Process inventory unavailable");
    td.colSpan = 5; tr.append(td); list.append(tr);
  }
}
function render() {
  const {status:s,bridge:b,server} = state;
  const g = s?.gpu;
  const gpuText = g ? gib(g.vram_used_mib) + " / " + gib(g.vram_total_mib) + " GiB · " + g.temp_c + " °C" : "GPU unavailable";
  $("gpu").textContent = gpuText;
  $("gpu").title = g?.name ?? "GPU unavailable";
  $("gpu-name").textContent = g?.name ?? "GPU";
  $("telemetry").textContent = g ? gpuText + " · " + g.gpu_util_pct + "% utilization" : "Telemetry unavailable";
  $("vram").max = g?.vram_total_mib || 1;
  $("vram").value = g?.vram_used_mib ?? 0;
  $("vram").hidden = !g;
  const model = state.registry?.humanizers.find(m=>m.id === server?.model_id)?.display_name;
  const inference = !s ? "Inference unavailable" : !s.llama_server_running ? "Inference idle" :
    !s.llama_server_managed ? "External server" : model ?? "Managed server";
  formatLabel($("loaded"),inference);
  for (const node of all(".server-state")) node.textContent = inference +
    (s?.llama_server_running ? " · " + s.llama_server_url + (s.llama_server_managed ? " · Owned by Studio" : " · Externally managed") : "");
  $("bridge").textContent = b?.online ? "Bridge · online" : "Bridge · offline";
  $("bridge").classList.toggle("good",!!b?.online);
  $("bridge-info").textContent = "Loopback 127.0.0.1:8765 · " + (b?.online ?
    "Online · SSH tunnel " + (b.vm_tunnel_connected ? "connected" : "disconnected") +
    "\n" + (b.active_action ?? "Idle") + " · " + b.queue_waiting + " waiting · " + state.agents.length + " async jobs" +
    "\nGPU · " + (b.resident_gpu_model || "No resident model") + " · Mesmer " + (b.mesmer_warm_model ?? "unloaded") :
    "Offline · " + (b?.error ?? "Status unavailable"));
  controls();
  renderInventory();
}
async function refresh() {
  if (fetching) return;
  fetching = true;
  try {
    snapshot = await api.get_diagnostics_snapshot();
    renderLog();
  } catch (err) { snapshot = null; failure(err); }
  finally { fetching = false; renderInventory(); }
}
function poll(fn,receive,interval) {
  let token = 0, timer = 0;
  async function tick() {
    clearTimeout(timer);
    const seq = ++token;
    let value = null;
    try { value = await fn(); } catch (err) { failure(err); }
    if (seq === token) {
      receive(value);
      timer = setTimeout(tick,interval);
    }
  }
  void tick();
  return tick;
}
let updateSystem, updateBridge;
function outcome(message) {
  for (const node of all(".outcome")) node.textContent = message;
  log(message);
}
async function control(action) {
  if (busy || state.job) return;
  if (action === "restart" && !await ask("Restart the MCP bridge?","In-memory agent results and idempotency keys will expire.")) return;
  busy = true;
  controls();
  outcome(pretty(action) + " requested…");
  try {
    if (action === "start") {
      const {ctx,model} = state.prefs;
      const r = await api.start_persistent_server({ctxSize:ctx,modelId:model});
      state.server = {...r,requested:r.already_running ? null : ctx};
      outcome(r.model_id + (r.already_running ? " already running" : " started") + (r.managed ? " · Managed" : " · External"));
    } else if (action === "stop") {
      const r = await api.stop_persistent_server();
      if (r.stopped) state.server = null;
      outcome(r.stopped ? "Managed server stopped." : "No managed server was stopped.");
    } else if (action === "unload") {
      const r = await api.bridge_stop_models();
      outcome("Warm server " + (r.stopped_warm_server ? "stopped" : "unchanged") +
        " · Mesmer " + (r.stopped_mesmer_worker ? "stopped" : "unchanged") +
        " · Server online " + r.warm_server_online + " · Mesmer resident " + (r.mesmer_warm_model ?? "none"));
    } else {
      const r = await api.restart_mcp_bridge();
      outcome(r.restarted && r.online ? "Bridge restarted · " + r.instance_id : "Bridge restart unconfirmed.");
    }
  } catch (err) { outcome(failure(err).message); }
  finally {
    await Promise.allSettled([updateSystem(),updateBridge(),refresh()]);
    busy = false; controls();
  }
}
export function initDiagnostics() {
  watch("job",controls);
  watch("prefs",render);
  watch("events",renderLog);
  watch("agents",render);
  for (const b of all("[data-drawer]")) b.addEventListener("click",()=>{
    $("engine").showModal(); void refresh();
  });
  for (const b of all("[data-engine]")) b.addEventListener("click",()=>control(b.dataset.engine));
  $("report").addEventListener("click",()=>copyText(JSON.stringify({
    gpu:state.status?.gpu,server:state.server,bridge:$("bridge-info").textContent,
    owned:snapshot?.owned_processes,bridge_owned:state.bridge?.owned_processes,
    recent:snapshot?.recent_events,events
  },null,2)));
  $("clear-log").addEventListener("click",()=>{
    events.length = 0; persist("studio.events",events); renderLog(); toast("Local event log cleared.");
  });
  render(); renderLog();
  updateSystem = poll(()=>api.get_system_status({skipGpu:false}),value=>{
    state.status = value;
    if (!value?.llama_server_managed) state.server = null;
    render(); emit("status");
  },4000);
  updateBridge = poll(()=>api.get_bridge_status(),value=>{
    state.bridge = value; render(); emit("bridge");
  },5000);
  setInterval(()=>{ if ($("engine").open) void refresh(); },5000);
}
