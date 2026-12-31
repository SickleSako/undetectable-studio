import {state,watch,emit,prefer,options,detectionOptions} from "./store.js";
import {$,all,el,button,formatLabel,uuid,pretty,toast,human,pct,lines,navigate} from "./dom.js";
import {api,failure,log} from "./ipc.js";
import {run} from "./jobs.js";
import {saveVersion} from "./library.js";
import {budgetFields} from "./budget.js";
import {issues,names,preflightCard} from "./analysis.js";

const files = new Map(), rows = new Map();
let filter = "All", generation = 0, selected = "", budget, running = false, polling = false;
const keyOf = path => path.replaceAll("/","\\").toLowerCase();
const scope = data => data?.mesmer_prose_after ?? data?.mesmer_prose ?? data?.mesmer_after ?? data?.mesmer;
export function eligible(file) {
  const score = scope(file.last);
  return file.valid && score?.status === "ok" && ["ai","ai_edited"].includes(score.verdict);
}
function manifest(flagged = false) {
  return Object.freeze([...files.values()].filter(f => f.valid && (!flagged || eligible(f)))
    .map(({file_id,path}) => Object.freeze({file_id,path})));
}
function paired() {
  const groups = new Map();
  for (const {last:r} of files.values()) {
    if (!r) continue;
    const pair = [human(r.mesmer_before),human(r.mesmer_after)];
    if (!pair.every(Number.isFinite)) continue;
    const key = r.detector_model_used;
    if (!groups.has(key)) groups.set(key,[]);
    groups.get(key).push(pair);
  }
  return [...groups].map(([id,pairs])=>{
    const avg = i => pct(pairs.reduce((sum,p)=>sum+p[i],0)/pairs.length);
    return names[id] + " (" + pairs.length + " paired) " + avg(0) + " → " + avg(1);
  }).join(" · ");
}
function desktop(file) {
  return {key:file.file_id, name:file.name, status:file.status, file,
    sub:file.error || file.last?.error || (file.words ?? "—") + " words · " + file.path,
    percent:file.percent, review:file.status === "review_required" || file.status === "error" || eligible(file)};
}
function items() {
  const list = [...files.values()].map(desktop);
  for (const agent of state.agents) list.push({key:"agent:" + agent.job_id,agent,
    name:"Agent · " + agent.job_id,sub:"OpenBot / Hermes",status:agent.status,
    review:["review_required","error"].includes(agent.status)});
  return list;
}
function patch(item) {
  let row = rows.get(item.key);
  if (!row) {
    row = button("",()=>select(item.key),"queue-row");
    row.append(el("strong"),el("span",null,"tag"),el("small"),el("progress"));
    row.lastChild.max = 100;
    rows.set(item.key,row);
  }
  const [name,status,note,bar] = row.children;
  name.textContent = item.name;
  status.textContent = pretty(item.status);
  status.classList.toggle("warn",!!item.review);
  note.textContent = note.title = item.sub;
  bar.hidden = item.percent == null;
  bar.value = item.percent ?? 0;
  bar.setAttribute("aria-label",item.name);
  row.setAttribute("aria-pressed",String(item.key === selected));
  return row;
}
function block(node,disabled) {
  node.dataset.blocked = String(disabled);
  node.disabled = disabled || !!state.job || !state.ready;
}
function render() {
  const valid = manifest(), flagged = manifest(true), list = items();
  $("queue-count").hidden = !list.length;
  $("queue-count").textContent = list.length;
  $("queue-summary").textContent = [valid.length + " ready · " + flagged.length + " flagged (prose first)",paired()].filter(Boolean).join(" · ");
  formatLabel($("run-files"),"Start queue (" + valid.length + ")");
  $("flagged-run").textContent = "Humanize flagged (" + flagged.length + ")";
  block($("run-files"),!valid.length);
  block($("scan-files"),!valid.length);
  block($("flagged-run"),!flagged.length);
  $("clear-queue").disabled = running || !files.size;
  const visible = list.filter(item => ({All:true,Agents:!!item.agent,Desktop:!!item.file,Review:item.review,Completed:item.status === "completed"})[filter]);
  const root = $("rows"), keys = new Set(visible.map(i=>i.key));
  for (const [key,row] of rows) if (!keys.has(key)) { row.remove(); rows.delete(key); }
  if (selected && !keys.has(selected)) {
    selected = "";
    $("file-details").textContent = "Select a file or agent job to inspect it.";
  }
  visible.forEach((item,index)=>{
    const node = patch(item);
    if (root.children[index] !== node) root.insertBefore(node,root.children[index] ?? null);
  });
  $("drop").hidden = filter === "Agents";
  if (!visible.length) root.setAttribute("data-empty",filter === "Agents" ? "No agent jobs." : "No matching jobs.");
}
function select(id) {
  selected = id;
  render();
  if (files.has(id)) details(files.get(id));
  else if (id.startsWith("agent:")) void agentDetails(id.slice(6));
}
function details(file) {
  if (selected !== file.file_id) return;
  const root = $("file-details");
  const info = file.last;
  root.replaceChildren(el("h2",file.name),el("p",file.path),el("p",pretty(file.status)));
  if (file.error || info?.error) root.append(el("p",file.error || info.error,"warn"));
  if (file.valid) root.append(el("p",file.words + " words · " + file.chunks + " chunks · " + file.images + " images"));
  if (info && !info.error) {
    const score = scope(info);
    if (info.mesmer_prose_after) {
      root.append(el("p","Prose · " + pct(human(info.mesmer_prose_before)) + " → " + pct(human(info.mesmer_prose_after)) + " human"));
    } else if (score && score !== info.mesmer_after) {
      root.append(el("p",(info.mesmer_prose ? "Prose" : "Full document") + " · " + pretty(score.verdict ?? score.status) + " · " + pct(human(score)) + " human"));
    }
    if (info.mesmer_after) root.append(el("p","Full document · " + pct(human(info.mesmer_before)) + " → " + pct(human(info.mesmer_after)) + " human"));
    if (info.mesmer_after_strict_9b) root.append(el("p","Strict 9B · " + pct(human(info.mesmer_after_strict_9b)) + " human"));
    if (info.preflight && ["completed","review_required"].includes(file.status)) root.append(preflightCard(info.preflight,true));
    for (const issue of issues(info)) root.append(el("p",issue,"warn"));
    if (info.output) root.append(button("Open output",()=>api.open_path({path:info.output})),button("Show in folder",()=>api.reveal_in_explorer({path:info.output})));
    else if ("output" in info) root.append(el("p","No output published.","warn"));
  }
  if (file.preview) root.append(el("p",file.preview));
  if (file.attempts.length) root.append(el("h3","Attempts"));
  for (const a of file.attempts) {
    root.append(el("p",a.time + " · " + a.kind + " · " + pretty(a.status) + (a.output ? " · " + a.output : "")));
  }
  const remove = button("Remove file",()=>{
    if (running) return;
    files.delete(file.file_id); render();
  });
  remove.disabled = running;
  root.append(remove);
}
async function inspect(paths,token = generation) {
  if (token !== generation || !paths.length) return;
  const known = new Set([...files.values()].map(f=>keyOf(f.path)));
  const fresh = [];
  for (const path of paths) {
    const key = keyOf(path);
    if (known.has(key)) continue;
    known.add(key);
    const file = {file_id:uuid(),name:path.split(/[\\/]/).at(-1),path,valid:false,status:"inspecting",attempts:[]};
    files.set(file.file_id,file);
    fresh.push(file);
  }
  if (!fresh.length) return toast("Files already in queue.");
  render();
  let response;
  try { response = (await api.inspect_files({paths:fresh.map(f=>f.path)})).files; }
  catch (err) { failure(err); response = []; }
  if (token !== generation) return;
  const results = new Map(response.map(r=>[keyOf(r.path ?? r.input),r]));
  for (const f of fresh) {
    if (!files.has(f.file_id)) continue;
    const item = results.get(keyOf(f.path));
    const error = !item ? "Inspection failed" : item.error || (!item.words ? "No readable words" : null);
    Object.assign(f,{valid:!error,error,status:error ? "error" : "ready",words:item?.words,
      chunks:item?.chunks,images:item?.images,preview:item?.preview});
    details(f);
  }
  render();
}
function start(scan,flagged = false) {
  const batch = manifest(flagged);
  if (!batch.length || running || state.job || !state.ready) return;
  const paths = batch.map(f=>f.path);
  let payload = {action:"detect_files",paths,...detectionOptions()};
  if (!scan) {
    const limit = budget.get();
    if (!limit || !$("rerolls").reportValidity()) return;
    payload = {action:"humanize_files",paths,...options($("batch-strict").checked),...limit,
      count_scope:$("count-scope").value,locked_terms:lines($("batch-terms").value),
      format_preset:$("format").value,strip_images:$("remove-images").checked,
      strip_page_breaks:$("remove-breaks").checked,max_rerolls:$("rerolls").valueAsNumber};
    if (state.prefs.folder) payload.output_dir = state.prefs.folder;
  }
  running = true;
  const members = batch.map(f=>files.get(f.file_id));
  for (const f of members) {
    f.status = "queued"; f.percent = 0;
    f.attempts.push({time:new Date().toLocaleTimeString(),kind:scan ? "Scan" : "Rewrite",status:"queued"});
    details(f);
  }
  render();
  function done(f,result) {
    if (!f || !result) return;
    f.last = result;
    f.percent = null;
    f.status = result.error ? "error" : issues(result).length ? "review_required" : "completed";
    Object.assign(f.attempts.at(-1),{status:f.status,output:result.output});
    details(f);
  }
  let active = -1;
  run(payload,{
    event(e) {
      if (e.type === "file_start" && Number.isInteger(e.index)) active = e.index;
      const idx = e.file_index ?? e.index ?? active;
      const f = members[idx];
      if (!f) return;
      if (e.type === "file_done") {
        done(f,e.result);
        if (idx === active) active = -1;
      } else if (["progress","file_start"].includes(e.type)) {
        f.status = "running"; f.percent = e.file_percent ?? e.percent ?? 0;
      }
      render();
    },
    result(data,late,id) {
      data.files.forEach((r,i)=>done(members[i],r));
      const errors = data.files.filter(f=>f.error).length;
      toast("Batch finished · " + errors + " failed · " + data.files.filter(f=>issues(f).length).length + " need review.",!!errors);
      return saveVersion("batch",{title:(scan?"Scan":"Rewrite") + " · " + paths.length + " documents",source:"",draft:""},data,false,id);
    },
    end(status) {
      running = false;
      for (const f of members) {
        if (["running","queued"].includes(f.status)) {
          f.status = status === "cancelled" ? "cancelled" : "error";
          f.attempts.at(-1).status = f.status;
          f.percent = null;
        }
        details(f);
      }
      render();
    }
  });
}
let request = 0;
async function agentDetails(jobId,cursor = 0) {
  const token = ++request, root = $("file-details");
  root.textContent = "Loading agent job…";
  const current = () => token === request && selected === "agent:" + jobId;
  try {
    const job = await api.bridge_job({operation:"get",jobId});
    if (!current()) return;
    root.replaceChildren(el("h2","Agent job"),el("p",jobId),el("p",pretty(job.status) + " · " + pretty(job.stage) + " · " + job.percent + "%"));
    if (job.error) root.append(el("p",job.error,"error"));
    if (["queued","running"].includes(job.status)) {
      root.append(button("Cancel agent job",async e=>{
        e.currentTarget.disabled = true;
        try {
          const result = await api.bridge_job({operation:"cancel",jobId});
          toast("Agent job · " + pretty(result.status));
        } finally { await refreshAgents(); if (current()) void agentDetails(jobId); }
      }));
    }
    root.append(button("Refresh details",()=>agentDetails(jobId)));
    if (!job.result) return;
    if (job.result.preflight) root.append(preflightCard(job.result.preflight,true));
    for (const [index,item] of (job.result.items ?? []).entries()) {
      if (!item.preflight) continue;
      root.append(el("h3",item.id || "Item " + (index + 1)),preflightCard(item.preflight,true));
      for (const issue of issues(item)) root.append(el("p",issue,"warn"));
    }
    for (const issue of issues(job.result)) root.append(el("p",issue,"warn"));
    const page = await api.bridge_job({operation:"diagnostics",jobId,cursor,limit:20});
    if (!current()) return;
    root.append(el("h3","Diagnostics · " + page.total));
    for (const entry of page.entries) root.append(el("pre",JSON.stringify(entry,null,2)));
    if (cursor) root.append(button("Previous",()=>agentDetails(jobId,Math.max(0,cursor-20))));
    if (page.next_cursor != null) root.append(button("Next",()=>agentDetails(jobId,page.next_cursor)));
  } catch (err) {
    if (current()) root.append(el("p","Could not load job details.","warn"));
    failure(err);
  }
}
export async function refreshAgents() {
  if (polling) return;
  polling = true;
  try {
    const jobs = state.bridge?.online ? (await api.bridge_job({operation:"list"})).jobs : [];
    state.agents = jobs;
    $("agent-state").textContent = state.bridge?.online ? jobs.length + " agent jobs" : "Bridge offline";
  } catch (err) {
    state.agents = []; $("agent-state").textContent = "Agent list unavailable";
    failure(err);
  } finally { polling = false; render(); emit("agents"); }
}
export async function initQueue() {
  budget = budgetFields($("batch-budget"));
  $("batch-strict").checked = state.prefs.strict;
  function displayProtections() {
    $("batch-assignment").checked = state.prefs.assignmentSafe;
    $("batch-flagged").checked = state.prefs.flaggedOnly;
  }
  watch("prefs",displayProtections);
  displayProtections();
  $("batch-assignment").addEventListener("change",e=>prefer("assignmentSafe",e.target.checked));
  $("batch-flagged").addEventListener("change",e=>prefer("flaggedOnly",e.target.checked));
  $("add-files").addEventListener("click",async ()=>{
    const token = generation;
    await inspect(await api.pick_documents(),token);
  });
  $("clear-queue").addEventListener("click",()=>{
    if (!running) { generation++; files.clear(); render(); }
  });
  $("run-files").addEventListener("click",()=>start(false));
  $("scan-files").addEventListener("click",()=>start(true));
  $("flagged-run").addEventListener("click",()=>start(false,true));
  $("refresh-queue").addEventListener("click",refreshAgents);
  for (const b of all("#filters button")) b.addEventListener("click",()=>{
    filter = b.textContent;
    for (const node of all("#filters button")) node.setAttribute("aria-pressed",String(node === b));
    render();
  });
  watch("job",render);
  watch("bridge",refreshAgents);
  render();
  const webview = globalThis.__TAURI__?.webview?.getCurrentWebview();
  if (!webview) return log("Native file drop unavailable");
  await webview.onDragDropEvent(({payload})=>{
    $("drop").classList.toggle("drag",["enter","over"].includes(payload.type));
    if (payload.type === "drop") {
      navigate("queue");
      $("filters").firstElementChild.click();
      void inspect(payload.paths);
    }
  });
}
