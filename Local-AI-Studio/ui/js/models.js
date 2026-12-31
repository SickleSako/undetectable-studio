import {state,watch,prefer,bounds,emit} from "./store.js";
import {api} from "./ipc.js";
import {$,all,el,button,toast} from "./dom.js";

function card(model,detector) {
  const root = el("article",null,"card model");
  const header = el("div",null,"row wrap");
  header.append(el("h3",model.display_name),el("span",model.installed ? "Installed" : "Missing",model.installed ? "good" : "warn"));
  root.append(header,el("p",(detector ? model.prompt_style : "Q6_K · " + model.prompt_style) + " · " +
    model.size_gb.toFixed(2) + " GiB · " + model.recommended_vram_gb + " GiB VRAM"));
  const path = el("small",model.file_path);
  root.append(path);
  if (detector) {
    const label = el("label"), check = el("input");
    check.type = "checkbox";
    check.dataset.detector = model.id;
    check.addEventListener("change",()=>{
      const ids = new Set(state.prefs.detectors);
      if (check.checked) ids.add(model.id);
      else ids.delete(model.id);
      prefer("detectors",[...ids]);
    });
    label.append(check,"Include in analysis");
    root.append(label);
  } else {
    const choose = button("Use model",()=>prefer("model",model.id));
    choose.dataset.model = model.id;
    choose.disabled = !model.installed;
    root.append(choose);
  }
  return root;
}
export async function registry() {
  const data = await api.get_model_registry();
  state.registry = data;
  for (const [key,id] of [["humanizers","model"],["detectors","primary"]]) {
    $(key).replaceChildren(...data[key].map(m=>card(m,key === "detectors")));
    $(id).replaceChildren(...data[key].map(m=>{
      const option = new Option(m.display_name + (m.installed ? "" : " · missing"),m.id);
      option.disabled = !m.installed;
      return option;
    }));
    if (!data[key].some(m=>m.id === state.prefs[id] && m.installed)) {
      const fallback = key === "humanizers" ? data.default_model_id : data[key].find(m=>m.installed)?.id;
      if (fallback) prefer(id,fallback);
    }
  }
  const installed = state.prefs.detectors.filter(id=>data.detectors.some(m=>m.id === id && m.installed));
  if (installed.length !== state.prefs.detectors.length) prefer("detectors",installed);
  emit("prefs");
}
function display() {
  const p = state.prefs;
  document.documentElement.dataset.theme = p.theme;
  document.documentElement.style.setProperty("--font-size",p.size + "px");
  $("size-label").value = p.size + " px";
  for (const key of ["theme","model","level","primary","ctx","best","seed","size"]) {
    if (document.activeElement !== $(key) || key !== "seed") $(key).value = p[key];
  }
  $("reading").value = p.level;
  $("strict").checked = p.strict;
  $("consensus").checked = p.consensusGate;
  $("escalate").checked = p.crossModelEscalation;
  for (const node of all("[data-model]")) {
    const active = node.dataset.model === p.model;
    node.setAttribute("aria-pressed",String(active));
    node.textContent = active ? "Selected" : "Use model";
  }
  for (const node of all("[data-detector]")) {
    const id = node.dataset.detector;
    node.checked = p.detectors.includes(id) || id === p.primary;
    node.disabled = id === p.primary || !state.registry?.detectors.find(m=>m.id === id)?.installed;
  }
  for (const node of all(".folder")) node.textContent = p.folder || state.status?.default_output_dir || "System default";
  $("effective").textContent = "Requested " + p.ctx + " tokens · Effective context unreported" +
    (state.server?.requested ? " · Server started with " + state.server.requested : "");
}
export function initModels() {
  $("reading").replaceChildren(...all("#level option").map(o=>o.cloneNode(true)));
  $("reading").addEventListener("change",e=>prefer("level",e.target.value));
  for (const key of ["theme","model","level","primary","ctx","best","seed","size"]) {
    $(key).addEventListener(key === "size" ? "input" : "change",({target})=>{
      let value = target.value;
      if (bounds[key]) {
        const [low,high] = bounds[key];
        if (!/^\d+$/.test(value) || Number(value)<low || Number(value)>high) {
          target.value = state.prefs[key];
          return toast("Enter a whole number from " + low + " to " + high + ".",true);
        }
        value = Number(value);
      }
      if (key === "model" && state.status?.llama_server_running && value !== state.server?.model_id) {
        toast("Stop the current warm server before running a different model.");
      }
      prefer(key,value);
    });
  }
  $("consensus").addEventListener("change",e=>prefer("consensusGate",e.target.checked));
  $("escalate").addEventListener("change",e=>prefer("crossModelEscalation",e.target.checked));
  $("strict").addEventListener("change",e=>{
    $("batch-strict").checked = e.target.checked;
    prefer("strict",e.target.checked);
  });
  for (const b of all("[data-folder]")) b.addEventListener("click",async ()=>{
    const dir = await api.pick_output_folder();
    if (dir) prefer("folder",dir);
  });
  $("reset-folder").addEventListener("click",()=>prefer("folder",""));
  $("registry-refresh").addEventListener("click",registry);
  watch("prefs",display);
  watch("status",display);
  display();
  return registry();
}
