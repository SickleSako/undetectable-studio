import {state, emit, watch, read, persist} from "./store.js";
import {api, failure, listenJobs, log, sequenceBuffer} from "./ipc.js";
import {$, all, pretty, toast} from "./dom.js";

const terminal = new Set(["error","cancelled","result"]);
let recovery, syncing = false;
let finished = read("studio.finished",null);
const stream = sequenceBuffer(envelope => {
  const job = state.job;
  if (!job || job.id !== envelope.job_id || job.done) return;
  const event = envelope.event;
  if (!terminal.has(event.type)) {
    if (event.type === "progress") {
      job.progress = event.percent;
      job.detail = event.detail || pretty(event.stage);
    }
    if (event.type === "file_start") job.detail = event.name;
    if (event.type === "meta") job.pid = event.llama_pid;
    emit("job");
    try { job.handlers.event?.(event); } catch (err) { failure(err); }
    return;
  }
  job.done = true;
  finished = job.id;
  persist("studio.finished",finished);
  log(job.action + " · " + job.id + " · " + event.type);
  try {
    if (event.type === "result") {
      const result = job.handlers.result?.(event.data,job.rev !== state.doc.docRev,job.id);
      Promise.resolve(result).catch(err => failure(err));
    } else if (event.type === "error") failure(event.message,job.action);
    else toast("Job cancelled.");
  } catch (err) { failure(err); }
  finally { release(job,event.type); }
});
function release(job,status) {
  if (state.job !== job) return;
  stream.close();
  state.job = null;
  emit("job");
  try { job.handlers.end?.(status); } catch (err) { failure(err); }
}
function create(action,handlers,id = null) {
  state.job = {action,handlers,id,rev:state.doc.docRev,detail:pretty(action),progress:null,cancelling:false};
  emit("job");
  return state.job;
}

/** @param {import("./contract").WorkerRequest} payload */
export async function run(payload,handlers = {}) {
  if (state.job || !state.ready) return toast("Wait for the current job to finish.");
  const job = create(payload.action,handlers);
  try {
    const {job_id} = await api.start_job({payload});
    job.id = job_id;
    log(job.action + " · " + job_id + " · started");
    stream.bind(job.id);
    emit("job");
  } catch (err) {
    release(job,"error");
    return failure(err);
  }
  await sync();
}
export async function sync() {
  if (syncing || (state.job && !state.job.id)) return;
  syncing = true;
  const before = state.job;
  try {
    const snapshot = await api.get_active_job_snapshot();
    if (state.job !== before) return;
    const id = snapshot.job_id ?? snapshot.events.at(-1)?.job_id;
    if (!id || id === finished) return;
    if (!state.job) {
      create("Recovered job",{result:recovery},id);
      stream.bind(id);
    }
    if (state.job?.id !== id) return;
    if (snapshot.cancelling) state.job.cancelling = true;
    stream.merge(snapshot);
    emit("job");
  } catch (err) { failure(err); }
  finally { syncing = false; }
}
async function cancel() {
  const job = state.job;
  if (!job?.id || job.cancelling) return;
  job.cancelling = true;
  emit("job");
  try {
    const reply = await api.cancel_job({jobId:job.id});
    if (!reply.cancelled) {
      job.cancelling = false;
      toast("Cancellation was not accepted. Checking job status.");
    }
  } catch (err) { job.cancelling = false; failure(err); }
  finally { emit("job"); await sync(); }
}
function render() {
  const job = state.job;
  for (const b of all("[data-run]")) b.disabled = !!job || !state.ready || b.dataset.blocked === "true";
  $("cancel").hidden = !job;
  $("cancel").disabled = !job?.id || job.cancelling;
  $("progress").hidden = !job;
  if (Number.isFinite(job?.progress)) $("progress").value = job.progress;
  else $("progress").removeAttribute("value");
  $("job").textContent = !job ? "Ready" : job.cancelling ? "Cancelling…" :
    (job.progress == null ? "" : Math.round(job.progress) + "% · ") + job.detail;
  $("job").title = $("job").textContent;
}
export async function initJobs(onRecovered) {
  recovery = onRecovered;
  watch("job",render);
  $("cancel").onclick = cancel;
  render();
  try {
    await listenJobs(e => {
      if (e.job_id === finished || (state.job?.id && e.job_id !== state.job.id)) return;
      stream.push(e);
      if (!state.job) void sync();
    });
  } catch (err) { failure(err,"Job listener unavailable. Using replay"); }
  await sync();
  state.ready = true;
  emit("job");
  setInterval(() => { if (state.job || state.status?.active_job_id) void sync(); },1500);
}
